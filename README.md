# castd

**Mirror your Android phone or tablet to a Fedora GNOME PC over Miracast.**

Open **Cast** (Screen mirroring) on the phone, pick your PC, click **Accept** on the PC, and the phone's screen and sound appear in a window. No app on the phone, no cloud, no router needed: phone and PC talk directly over Wi-Fi Direct.

Linux has had no maintained, desktop-integrated Miracast receiver; castd is one for GNOME on Wayland.

---

## Features

- Works with the phone's built-in Cast / Screen mirroring (tested with Xiaomi HyperOS: Xiaomi 14 Civi)
- Up to **1080p60** video with GPU decoding (NVIDIA NVDEC, VA-API, or software fallback) and AAC or LPCM audio, kept in sync
- **Quick Settings toggle** ("Mirroring") with status, Disconnect and Settings
- **Accept / Decline / Always Allow prompt**; trusted phones connect without asking; every request is declined while the screen is locked
- **The window takes the phone's shape**: no black bars around a phone or tablet, and it turns with the phone
- **Screenshots** (Ctrl+S) and **recordings** (Ctrl+R, saved as MP4 without re-encoding the video)
- **Control the phone from the PC** (experimental): Miracast input, or USB debugging as a fallback
- Keeps the PC awake and the screen on while a phone is shown
- Runs as your user (no root at runtime); NetworkManager keeps managing your Wi-Fi
- Doesn't need a Wi-Fi network: your PC can stay on Ethernet, the Wi-Fi card is only used for the direct link
- Settings: display name, ask/always accept, trusted phones, fullscreen on start, network buffer (delay vs. smoothness), phone control

---

## Requirements

- Fedora 40+ (tested on Fedora 44), GNOME Shell 47–50 on Wayland
- A Wi-Fi card that supports Wi-Fi Direct (P2P client), e.g. MediaTek MT7921, most Intel cards
- Wi-Fi turned on (no network has to be joined)
- GStreamer (tested with 1.28) with `gstreamer1-plugins-good`, `-bad-free` and `gstreamer1-plugin-gtk4` (setup.sh offers to install what's missing)

---

## Installation

```bash
git clone https://github.com/PrathameshBende/castd.git && cd castd
./setup.sh
```

`setup.sh` installs the app to `~/.local/share/castd`, the settings schema, the GNOME extension and a systemd user service, and asks for sudo **once** to install a D-Bus policy that lets your user (only) use wpa_supplicant's Wi-Fi Direct API. Re-run it any time to update. `./setup.sh --uninstall` removes all of it again (it asks whether to forget your settings too; screenshots and recordings stay).

**Log out and back in once** after the first install so GNOME Shell loads the extension (Wayland can't reload the Shell). Until then castd accepts phones without asking.

## Usage

1. On the phone: pull down Control Center → **Cast** (other brands: Screen mirroring / Smart View) and pick your PC, shown under its name (e.g. "fedora").
2. On the PC: click **Accept** in the notification, or **Always Allow** to let this phone connect without asking from now on (not while the screen is locked; remove it again under *Trusted phones* in Wireless Display Settings).
3. The mirroring window opens. **F11**, **f** or double-click toggles fullscreen, **Esc** leaves it, **Ctrl+Q** or closing the window ends the cast.
4. The window shapes itself to the phone's screen (tall for a phone held upright, wide for a tablet) and reshapes when the phone turns, about 2 s after the turn. castd finds the screen by the black bars the phone puts around it in the video; a mostly black screen can't be told from the bars, so the window only grows while the phone keeps its orientation. Fullscreen and maximized windows keep their size and just drop the bars. **Ctrl+S** saves a screenshot of the phone's screen (without the bars) to Pictures/Screenshots. **Ctrl+R** starts and stops a recording (the whole video as the phone sends it, bars included); it is saved to Videos/Screencasts as MP4 when you stop it or the cast ends (the title shows ● while recording).

While a phone is shown, castd keeps the screen on and the PC from suspending.

**Controlling the phone from the PC (experimental).** Switch on *Control the phone from this PC* in Wireless Display Settings, then start a new cast. Click to tap, drag to swipe, right-click for Back, scroll with the wheel, pinch or twist two fingers on the touchpad to zoom or rotate (or hold Ctrl and turn the wheel to zoom), type on the keyboard; F11 and Ctrl+Q stay with the window. A note at the bottom of the window says which way castd is controlling the phone:

- **Miracast input** (UIBC), if the phone offers it: wireless, nothing to set up, live touch, and it wins whenever it works. Whether a phone offers it is up to its maker; a Xiaomi Pad 6 (HyperOS 2) does. The phone accepts one Miracast input connection per cast.
- **USB debugging**, for phones without Miracast input (and for Home, which Miracast input has no key for). Needs `adb` on the PC (`sudo dnf install android-tools`) and, once, on the phone: Settings → About phone → tap the OS version 7 times; then Developer options → **USB debugging** on (Xiaomi: also **USB debugging (Security settings)**, which asks you to sign in to a Mi account). Plug in the cable and tap **Allow** on the phone. To go wireless afterwards, run `adb tcpip 5555` once with the cable in: castd then also finds the phone over the cast's own Wi-Fi link (until the phone restarts), but uses the cable whenever it is plugged in. On Android 11 and later touches go out live (press, drag and release as you do them, about 50 ms each to reach the phone); older phones get one tap or swipe when you release the button. Typing is plain ASCII.

While you control the phone, the picture is shown as soon as it can be (about 130 ms sooner than in sync with the sound), so taps show up on the PC sooner; the sound trails the picture by that much until control stops. The click that brings the window to the front only focuses it and doesn't tap the phone.

What castd found out is in the log: `journalctl --user -u castd | grep -iE "uibc|phone control"`.

Turn receiving on/off from Quick Settings → **Mirroring**; its arrow menu has Disconnect and **Wireless Display Settings**.

Logs: `journalctl --user -u castd -f`. During a cast the player prints stats every 10 s and when it closes (network loss, frames shown/dropped, audio buffers played/late).

---

## How it works

```
phone ──Wi-Fi Direct──▶ wpa_supplicant ◀── castd/p2p.py (advertises as a Miracast display,
                         (via NetworkManager)               accepts push-button pairing)
phone :7236 ◀──RTSP──── castd/rtsp.py      (WFD negotiation M1–M7, keep-alives, IDR requests)
phone ──RTP/MPEG-TS──▶ castd/player_app.py (GTK4 window: H.264 + AAC via GStreamer)
                         castd/control.py   (phone control: Miracast input or USB debugging)
                         castd/daemon.py    (state machine, session D-Bus API local.castd)
                         castd@local/       (GNOME Shell extension: toggle, prompt, settings)
```

Notes from building it, in case you hit the same walls:
- NetworkManager tears down any Wi-Fi Direct group it didn't start, so castd lets NM own the link (an in-memory `wifi-p2p` connection) and only talks to wpa_supplicant for advertising and pairing.
- Phones usually make themselves group owner and hand out the IP over EAPOL; castd reads it from wpa_supplicant instead of running DHCP.
- tsdemux can expose a partial program (audio only) first when joining a stream; the player always relinks to the newest pads or audio silently goes nowhere.

---

## Development

```bash
python3 -m pytest tests            # unit tests (RTSP handshake against a fake phone, WFD tables)
tools/e2e_headless.sh              # full end-to-end test without a phone (see below)
```

**Dummy phone.** `tools/dummy_phone.py` is a software Miracast source: it plays the phone's side after pairing (same message order as the Xiaomi), streams a test pattern with a clock and ticking audio, and can end the session by stopping (TEARDOWN), hanging up, or waiting for castd. Wi-Fi Direct can't be faked with one radio, so `castd-daemon.py --dev` replaces it: the dummy phone asks to connect over D-Bus (`DevRequest`) instead of a radio.

**All tests.** `tools/e2e_all.sh` runs the unit tests and every end-to-end scenario below (about 6 minutes) and prints a summary.

**End-to-end test.** `tools/e2e_headless.sh` starts a hidden GNOME Shell with the extension, the daemon in `--dev` mode and the dummy phone, clicks Accept (or Decline) in the real prompt, screenshots the mirroring window, and checks that video and audio played. It runs on a private session bus with its own settings, so it never touches your desktop. Options via environment: `ANSWER=decline|none` (none: the phone gives up while the prompt is open), `RADIO=1` (Wi-Fi off mid-cast, back on, cast again), `DELAY=1` (measure screen-to-screen delay), `MODE=<mode>` (every progressive CEA mode, `640x480p60` to `1080p60`; default 1080p60), `TABLET=1` (a "Xiaomi Pad 6": 16:10 picture pillarboxed into 1080p30; the window must take its shape), `CASTD_BOX_DUMP=<file.pgm>` (saves the grey copy castd looks for the black bars in), `DURATION=40`, `END=teardown|hangup`, `OUT=<dir>`, `CONTROL=1` / `CONTROL=adb` (phone control over Miracast input / over USB debugging against a fake adb, `tools/fakeadb/adb`; add `UIBC_TOO=1` for a phone that takes both, where Miracast input must win and adb only does Home; other scenarios get an adb with no phones, `tools/noadb/adb`, so a real phone plugged into the PC never receives test input: a synthetic mouse and keyboard tap, drag, scroll, pinch with Ctrl + wheel, type and click Back in the window, and the test checks what reaches the phone), `TRUST=1` (Always Allow, a trusted phone connecting without a prompt, an unknown one still asked, everything declined while locked), `PREFS=1` (opens the settings window and screenshots it), `RECORD=1` (Ctrl+S and Ctrl+R through a synthetic keyboard; checks the PNG and the MP4, including a recording still running when the cast ends), `AUDIO=lpcm` (the dummy phone sends LPCM packed as Android does, via `tools/tsmux.py`), `WIFI=fake` (see below). Every run also checks that the PC is kept awake during the cast (a fake session manager records the request). Test audio is muted, under its own name in the sound settings ("castd tests"; real casts play as "castd"), so the remembered mute never reaches a real cast; screenshots and recordings go to the test directory. Audio timing varies between runs, so judge audio changes over several runs.

**Dummy Wi-Fi.** `WIFI=fake tools/e2e_headless.sh` runs the real daemon (not `--dev`) against a fake wpa_supplicant, NetworkManager (`tools/fakebin/nmcli`) and logind (`tools/fake_wifi.py`) on a private system bus, so the actual Wi-Fi Direct code is exercised: advertising, pairing, Accept / Decline, the phone withdrawing, Wi-Fi turned off and on mid-cast, suspend and resume, wpa_supplicant restarting, and the phone dropping the link. The fakes refuse to run outside the test, and your real Wi-Fi is never touched.

**Delay.** `tools/measure_delay.py` reads a clock the dummy phone draws as squares (`--clock-code`) back from screenshots of castd's window. With the defaults, phone frame to PC screen is about 350 ms in the test setup (castd's own buffering: 200 ms).

Layout: `castd/` daemon, player, phone control (`control.py`), screenshots and recordings (`capture.py`), `castd@local/` GNOME extension, `data/` schema, D-Bus policy and service unit, `tools/` dummy phone and e2e test, `spike/` the original proof of concept.

## Limitations

- Receives only (the PC can't cast to a TV), H.264 with AAC or LPCM audio, no HDCP-protected content
- Phone control: two fingers at most, from a touchpad pinch or twist or Ctrl + wheel, and only over Miracast input (USB debugging is single touch); Home only over USB debugging
- One phone at a time
- Audio can make one small correction (~0.1 s) in the first seconds of a cast
- Wi-Fi off/on, suspend and tablet behaviour are tested against the dummy Wi-Fi stack and dummy phone only so far
- Tested with Xiaomi HyperOS; other phones should work if they speak standard Miracast, reports welcome

## License

GPL-2.0-or-later. See [LICENSE](LICENSE).
