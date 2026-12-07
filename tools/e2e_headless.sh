#!/usr/bin/env bash
# End-to-end test without a phone or a visible window:
#   hidden GNOME Shell (headless) + the castd extension + castd-daemon --dev
#   + tools/dummy_phone.py. Clicks Accept/Decline in the extension's prompt,
#   screenshots the mirroring window, and checks the stats.
#
# Everything runs on a private session bus with its own settings (XDG dirs set
# BEFORE dbus-run-session, so dconf never touches the real user settings).
#
#   tools/e2e_headless.sh                       # accept, 1080p60, 20 s
#   ANSWER=decline tools/e2e_headless.sh
#   ANSWER=none tools/e2e_headless.sh           # phone gives up while the prompt is open
#   RADIO=1 tools/e2e_headless.sh               # Wi-Fi off mid-cast, back on, cast again
#   DELAY=1 [LATENCY_MS=80] tools/e2e_headless.sh  # measure screen-to-screen delay
#   WIFI=fake tools/e2e_headless.sh             # real daemon vs. dummy Wi-Fi stack
#   TABLET=1 MODE=1080p30 tools/e2e_headless.sh  # tablet profile (Xiaomi Pad 6, 16:10)
#   MODE=720p30 DURATION=40 END=hangup tools/e2e_headless.sh
#   CONTROL=1 tools/e2e_headless.sh             # phone control over Miracast input (UIBC)
#   CONTROL=adb tools/e2e_headless.sh           # phone control over USB debugging (fake adb)
#   CONTROL=adb UIBC_TOO=1 tools/e2e_headless.sh  # Miracast input wins over adb
#   TRUST=1 tools/e2e_headless.sh               # trusted phones: Always Allow, lock screen
#   PREFS=1 tools/e2e_headless.sh               # open the settings window, screenshot it
#   RECORD=1 tools/e2e_headless.sh              # Ctrl+S screenshot, Ctrl+R recordings
#   AUDIO=lpcm tools/e2e_headless.sh            # phone picks LPCM audio (as Android packs it)
#
# Results (logs, screenshot) go to $OUT (default: a new temp dir).
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${1:-}" != "--inner" ]]; then
  OUT="${OUT:-$(mktemp -d /tmp/castd-e2e.XXXXXX)}"
  mkdir -p "$OUT"
  T="$OUT/env"
  rm -rf "$T"; mkdir -p "$T/data/gnome-shell/extensions" "$T/config" "$T/data/glib-2.0/schemas"
  # the extension under test, with its schema
  cp -r "$REPO/castd@local" "$T/data/gnome-shell/extensions/"
  mkdir -p "$T/data/gnome-shell/extensions/castd@local/schemas"
  for d in "$T/data/gnome-shell/extensions/castd@local/schemas" "$T/data/glib-2.0/schemas"; do
    cp "$REPO/data/org.gnome.shell.extensions.castd.gschema.xml" "$d/"
  done
  glib-compile-schemas "$T/data/gnome-shell/extensions/castd@local/schemas"
  glib-compile-schemas "$T/data/glib-2.0/schemas"
  # screenshots and recordings land in the test dir, not in ~/Pictures, ~/Videos
  printf 'XDG_PICTURES_DIR="%s"\nXDG_VIDEOS_DIR="%s"\n' "$OUT/pictures" "$OUT/videos" \
    > "$T/config/user-dirs.dirs"
  # test-only helper: unsafe mode (enables Shell.Eval / Screenshot) + Main for Eval
  H="$T/data/gnome-shell/extensions/castd-e2e@local"; mkdir -p "$H"
  echo '{"uuid":"castd-e2e@local","name":"castd e2e helper","description":"test only","shell-version":["47","48","49","50"]}' > "$H/metadata.json"
  cat > "$H/extension.js" <<'EOF'
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
export default class {
  enable() {
    global.context.unsafe_mode = true; globalThis.E2EMain = Main;
    // synthetic mouse/keyboard for CONTROL=1, like a real user at the PC
    const seat = Clutter.get_default_backend().get_default_seat();
    const t = () => GLib.get_monotonic_time();
    let ptr = null, kbd = null;
    const p = () => (ptr ??= seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE));
    const k = () => (kbd ??= seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE));
    globalThis.E2EInput = {
      move: (x, y) => p().notify_absolute_motion(t(), x, y),
      button: (down, b = Clutter.BUTTON_PRIMARY) => p().notify_button(t(), b,
        down ? Clutter.ButtonState.PRESSED : Clutter.ButtonState.RELEASED),
      scroll: down => p().notify_discrete_scroll(t(),
        down ? Clutter.ScrollDirection.DOWN : Clutter.ScrollDirection.UP, Clutter.ScrollSource.WHEEL),
      key: keyval => { k().notify_keyval(t(), keyval, Clutter.KeyState.PRESSED);
                       k().notify_keyval(t(), keyval, Clutter.KeyState.RELEASED); },
      hold: (keyval, down) => k().notify_keyval(t(), keyval,
        down ? Clutter.KeyState.PRESSED : Clutter.KeyState.RELEASED),
      ctrl: keyval => { k().notify_keyval(t(), Clutter.KEY_Control_L, Clutter.KeyState.PRESSED);
                        k().notify_keyval(t(), keyval, Clutter.KeyState.PRESSED);
                        k().notify_keyval(t(), keyval, Clutter.KeyState.RELEASED);
                        k().notify_keyval(t(), Clutter.KEY_Control_L, Clutter.KeyState.RELEASED); },
    };
  }
  disable() {}
}
EOF
  real_dconf="$HOME/.config/dconf/user"
  before="$(stat -c %Y "$real_dconf" 2>/dev/null || echo none)"
  dconf dump / > "$OUT/real-dconf-before.txt" 2>/dev/null || true   # read-only
  status=0
  # XDG_CURRENT_DESKTOP=GNOME: portals pick their GNOME backends, as on a real desktop
  XDG_DATA_HOME="$T/data" XDG_CONFIG_HOME="$T/config" OUT="$OUT" XDG_CURRENT_DESKTOP=GNOME \
    timeout 300 env -u WAYLAND_DISPLAY -u DISPLAY -u WAYLAND_SOCKET \
    dbus-run-session -- "$0" --inner 2>"$OUT/session.log" || status=$?
  after="$(stat -c %Y "$real_dconf" 2>/dev/null || echo none)"
  if [[ "$before" != "$after" ]]; then
    dconf dump / > "$OUT/real-dconf-after.txt" 2>/dev/null || true
    changes="$(diff "$OUT/real-dconf-before.txt" "$OUT/real-dconf-after.txt" | grep '^[<>]' | head -20)"
    if grep -qiE "castd|Dummy Phone|welcome-dialog|enabled-extensions" <<< "$changes"; then
      echo "!! the test changed the real dconf database:" >&2; echo "$changes" >&2; status=1
    else  # the real desktop wrote something meanwhile (not ours): show it, don't fail
      echo "note: the real desktop changed dconf during the test (not castd keys):" >&2
      echo "${changes:-  (database rewritten, no key changes)}" | sed 's/^/  /' >&2
    fi
  fi
  echo "logs and screenshot: $OUT"
  exit "$status"
fi

# ---- inside the private session ------------------------------------------------
T="$OUT/env"
[[ "${XDG_CONFIG_HOME:-}" == "$T/config" ]] || { echo "settings not isolated; refusing" >&2; exit 1; }
# Nothing started in here may reach the real desktop: no display until the test
# shell's own is known (D-Bus-activated apps get it from the activation env below)
[[ -z "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]] || { echo "real display visible; refusing" >&2; exit 1; }
ANSWER="${ANSWER:-accept}"; MODE="${MODE:-1080p60}"; DURATION="${DURATION:-20}"
END="${END:-teardown}"; RTP_PORT="${RTP_PORT:-11028}"; RTSP_PORT="${RTSP_PORT:-17236}"
DISPLAY_NAME="wayland-castd-e2e-$$"
pids=()
cleanup() { for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; wait 2>/dev/null || true; }
trap cleanup EXIT

gsettings set org.gnome.shell enabled-extensions "['castd-e2e@local', 'castd@local']"
gsettings set org.gnome.shell welcome-dialog-last-shown-version '999'
gsettings set org.gnome.shell.extensions.castd accept-mode ask
[[ -n "${CONTROL:-}" ]] && gsettings set org.gnome.shell.extensions.castd phone-control true
if [[ "${DELAY:-}" == 1 ]]; then
  gsettings set org.gnome.shell.extensions.castd start-fullscreen true
  [[ -n "${LATENCY_MS:-}" ]] && gsettings set org.gnome.shell.extensions.castd latency-ms "$LATENCY_MS"
fi

# A fake session manager records the player's "keep the screen on" requests. It
# must exist before the Shell starts the portals, which look for it only once.
CASTD_E2E=1 python3 -W ignore "$REPO/tools/fake_session_manager.py" > "$OUT/sessionmanager.log" 2>&1 & pids+=($!)
for _ in $(seq 20); do grep -q ready "$OUT/sessionmanager.log" && break; sleep 0.25; done

gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 \
  --wayland-display "$DISPLAY_NAME" > "$OUT/shell.log" 2>&1 & pids+=($!)

shell_eval() {  # JS in the test shell; prints the result
  python3 - "$1" <<'PY'
import sys
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
ok, out = bus.call_sync("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell", "Eval",
    GLib.Variant("(s)", (sys.argv[1],)), None, 0, 5000, None).unpack()
print(out if ok else "ERR " + out)
PY
}
wait_for() {  # wait_for <seconds> <command...>
  local n=$(( $1 * 4 )); shift
  for ((i = 0; i < n; i++)); do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; done
  return 1
}
prop() {
  gdbus call --session --dest local.castd --object-path /local/castd \
    --method org.freedesktop.DBus.Properties.Get local.castd.Daemon "$1" 2>/dev/null \
    | sed -E "s/^\(<'?//; s/'?>,\)$//"
}
fail() { echo "FAIL: $*"; exit 1; }
shell_ready() { [[ "$(shell_eval 'global.context.unsafe_mode')" == true ]]; }
state_is() { [[ "$(prop State)" == "$1" ]]; }

wait_for 30 shell_ready \
  || fail "test shell did not start (see shell.log)"
dbus-update-activation-environment WAYLAND_DISPLAY="$DISPLAY_NAME" XDG_CURRENT_DESKTOP=GNOME

if [[ "${WIFI:-}" == fake ]]; then
  source "$REPO/tools/e2e_wifi_scenarios.sh"   # real daemon + dummy Wi-Fi stack
fi

# Never the real adb: a phone plugged into this PC would get the test's taps.
# CONTROL=adb: a fake phone behind adb (tools/fakeadb/adb); otherwise no phones.
ctlenv=(PATH="$REPO/tools/noadb:$PATH")
[[ "${CONTROL:-}" == adb ]] && ctlenv=(PATH="$REPO/tools/fakeadb:$PATH" CASTD_FAKE_ADB_LOG="$OUT/adb.log")
env "${ctlenv[@]}" CASTD_MUTE=1 WAYLAND_DISPLAY="$DISPLAY_NAME" GDK_BACKEND=wayland PYTHONUNBUFFERED=1 \
  python3 "$REPO/castd-daemon.py" --dev --rtp-port "$RTP_PORT" > "$OUT/daemon.log" 2>&1 & pids+=($!)
wait_for 15 grep -q "prompter registered" "$OUT/daemon.log" \
  || fail "the extension did not register with castd (see daemon.log)"

if [[ "${PREFS:-}" == 1 ]]; then
  gsettings set org.gnome.shell.extensions.castd trusted-devices "['Xiaomi 14 Civi', 'Xiaomi Pad 6']"
  WAYLAND_DISPLAY="$DISPLAY_NAME" gnome-extensions prefs castd@local > "$OUT/prefs.log" 2>&1 || true
  prefs_win() { [[ "$(shell_eval "String(global.get_window_actors().some(a => /castd|Wireless|Mirroring/i.test(a.meta_window.get_title() ?? '')))")" == '"true"' ]]; }
  wait_for 15 prefs_win || fail "settings window did not open: $(shell_eval "JSON.stringify(global.get_window_actors().map(a => a.meta_window.get_title()))")"
  shell_eval "E2EMain.overview.hide()" >/dev/null; sleep 2
  gdbus call --session --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot \
    --method org.gnome.Shell.Screenshot.Screenshot false false "$OUT/prefs.png" >/dev/null
  # Synthetic input doesn't reach this (separate gjs) window in the hidden shell, so
  # change the list from outside: the open window must rebuild it (same code path
  # as its trash buttons), then screenshot the whole page in a taller window.
  gsettings set org.gnome.shell.extensions.castd trusted-devices "['Xiaomi Pad 6']"
  gsettings set org.gnome.shell.extensions.castd phone-control true
  shell_eval "(() => { const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_wm_class() === 'org.gnome.Shell.Extensions'); w.move_resize_frame(false, 340, 40, 600, 1300); return 1; })()" >/dev/null
  shell_eval "E2EMain.messageTray.getSources().forEach(s => s.destroy())" >/dev/null
  sleep 1.5
  gdbus call --session --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot \
    --method org.gnome.Shell.Screenshot.Screenshot false false "$OUT/prefs2.png" >/dev/null
  grep -iE "error|exception" "$OUT/session.log" | grep -iE "prefs|castd" && fail "errors from the settings window"
  echo "PASS: settings window ($OUT/prefs.png, prefs2.png)"; exit 0
fi
if [[ "${TRUST:-}" == 1 ]]; then
  source "$REPO/tools/e2e_trust.sh"
fi
giveup=(); [[ "$ANSWER" == none ]] && giveup=(--give-up-after 4)
[[ "${DELAY:-}" == 1 ]] && giveup+=(--clock-code)
[[ "${TABLET:-}" == 1 ]] && giveup+=(--tablet)
[[ "${AUDIO:-}" == lpcm ]] && giveup+=(--audio lpcm)
if [[ "${CONTROL:-}" == 1 ]]; then  # phone takes the input offer, switches it on 2 s in
  MODE=720p30; DURATION=$(( DURATION > 30 ? DURATION : 30 ))
  giveup+=(--uibc 17239 --uibc-enable-after 2)
elif [[ "${RECORD:-}" == 1 ]]; then
  MODE=720p30; DURATION=$(( DURATION > 24 ? DURATION : 24 ))
elif [[ "${CONTROL:-}" == adb ]]; then  # no Miracast input: castd falls back to adb
  MODE=720p30; DURATION=$(( DURATION > 30 ? DURATION : 30 ))
  giveup+=(--aspect 1220:2712)
  # UIBC_TOO=1: the phone also takes Miracast input, which castd must then prefer
  [[ "${UIBC_TOO:-}" == 1 ]] && giveup+=(--uibc 17239)
fi
python3 "$REPO/tools/dummy_phone.py" --port "$RTSP_PORT" --mode "$MODE" "${giveup[@]}" \
  --duration "$DURATION" --end "$END" --keepalive 8 > "$OUT/phone.log" 2>&1 &
phone=$!; pids+=($phone)
wait_for 10 state_is request || fail "castd did not ask (state $(prop State))"

prompt_open() {
  [[ "$(shell_eval "String(E2EMain.messageTray.getSources().flatMap(s => s.notifications).some(n => /wants to share/.test(n.title)))")" == '"true"' ]]
}
if [[ "$ANSWER" == none ]]; then
  prompt_open || fail "no connection prompt in the shell"
  phone_status=0; wait "$phone" || phone_status=$?
  grep -E "gave up" "$OUT/phone.log" || true
  [[ $phone_status -eq 0 ]] || fail "the phone's request was not withdrawn"
  wait_for 3 state_is idle || fail "castd did not go back to idle"
  sleep 0.5
  prompt_open && fail "the prompt stayed open after the phone gave up"
  echo "PASS: phone gave up, prompt closed, castd idle"; exit 0
fi
label=Accept; [[ "$ANSWER" == decline ]] && label=Decline
clicked="$(shell_eval "(() => { const n = E2EMain.messageTray.getSources().flatMap(s => s.notifications).find(n => n.actions.some(a => a.label === '$label')); if (!n) return 'no prompt'; n.actions.find(a => a.label === '$label').activate(); return n.title; })()")"
echo "prompt: $clicked -> $label"
[[ "$clicked" == *"wants to share"* ]] || fail "no connection prompt in the shell"

if [[ "$ANSWER" == decline ]]; then
  wait_for 5 state_is idle || fail "castd did not go back to idle"
  kill "$phone" 2>/dev/null || true
  echo "PASS: declined, castd idle"; exit 0
fi

wait_for 20 state_is mirroring || fail "never reached mirroring (state $(prop State))"

if [[ "${TABLET:-}" == 1 ]]; then  # the window takes the 16:10 screen's shape, no bars
  shaped() { grep -q "phone screen fills 1728x1080 of the 1920x1080 stream; window now" "$OUT/daemon.log"; }
  wait_for 8 shaped || fail "the window did not take the tablet's 16:10 shape"
  echo "window: shaped to the tablet's 16:10 screen ($(grep -o "window now [0-9x]*" "$OUT/daemon.log" | tail -1))"
fi

if [[ "${RADIO:-}" == 1 ]]; then
  radio() { gdbus call --session --dest local.castd --object-path /local/castd \
    --method local.castd.Daemon.DevRadio "$1" >/dev/null; }
  sleep 3
  radio false
  wait_for 5 state_is error || fail "Wi-Fi off: state $(prop State), expected error"
  echo "Wi-Fi off: $(prop Error)"
  wait "$phone" || true
  grep -E "failed|ended" "$OUT/phone.log" | tail -1
  no_player() { ! pgrep -f "^[^ ]*python3 -m castd.player_app --title Dummy" >/dev/null; }
  wait_for 3 no_player || fail "the player window stayed open"
  sleep 6
  state_is error || fail "came back while Wi-Fi was still off"
  radio true
  wait_for 12 state_is idle || fail "did not recover after Wi-Fi came back (state $(prop State))"
  echo "Wi-Fi back: castd idle again"
  gsettings set org.gnome.shell.extensions.castd accept-mode always
  python3 "$REPO/tools/dummy_phone.py" --port "$RTSP_PORT" --mode 720p30 --duration 6 \
    > "$OUT/phone2.log" 2>&1 || fail "second cast after Wi-Fi came back failed"
  grep -E "ended cleanly" "$OUT/phone2.log"
  echo "PASS: recovered from Wi-Fi off/on"; exit 0
fi
if [[ "${CONTROL:-}" == 1 ]]; then
  source "$REPO/tools/e2e_control.sh"
elif [[ "${CONTROL:-}" == adb ]]; then
  source "$REPO/tools/e2e_control_adb.sh"
fi
if [[ "${RECORD:-}" == 1 ]]; then
  source "$REPO/tools/e2e_record.sh"
fi
if [[ "${DELAY:-}" == 1 ]]; then
  sleep 3
  shell_eval "E2EMain.overview.hide()" >/dev/null
  sleep 1.5
  python3 "$REPO/tools/measure_delay.py" 20 | tee "$OUT/delay.txt"
fi
sleep $(( DURATION / 2 ))
gdbus call --session --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot \
  --method org.gnome.Shell.Screenshot.Screenshot false false "$OUT/screenshot.png" >/dev/null || true
toggle="$(shell_eval "(() => { const e = E2EMain.extensionManager.lookup('castd@local').stateObj; return e._indicator.toggle.subtitle; })()")"
echo "quick settings subtitle while mirroring: $toggle"

phone_status=0; wait "$phone" || phone_status=$?
wait_for 10 state_is idle || fail "castd did not return to idle"
sleep 1

# ---- checks ---------------------------------------------------------------------
echo "--- phone"; grep -E "streaming|ended|failed|hanging" "$OUT/phone.log" || true
echo "--- castd"; grep -E "castd-player: (stats|stream|.*moved|.*frames shown|playback error|warning)|session over|ending session" "$OUT/daemon.log" | sed 's/^.*castd-player: //' || true
ok=1
[[ $phone_status -eq 0 ]] || { echo "phone exited with $phone_status"; ok=0; }
grep -q "first frame shown" "$OUT/daemon.log" || { echo "no video frame shown"; ok=0; }
grep -qE "audio [0-9]+ in, [1-9][0-9]* played" "$OUT/daemon.log" || { echo "no audio played"; ok=0; }
grep -q "playback error" "$OUT/daemon.log" && { echo "playback error"; ok=0; }
if [[ "${AUDIO:-}" == lpcm ]]; then
  grep -q "phone chose .*audio LPCM 00000002 00" "$OUT/daemon.log" \
    && grep -q "stream audio_.*audio/x-private2-lpcm" "$OUT/daemon.log" \
    && echo "LPCM audio negotiated and decoded" || { echo "no LPCM audio path"; ok=0; }
fi
if [[ "${RECORD:-}" == 1 ]]; then  # the recording left running when the phone stopped
  two_saved() { [[ $(grep -c "recording saved: .*\.mp4" "$OUT/daemon.log") -ge 2 ]]; }
  if wait_for 20 two_saved; then
    echo "recording running at the end of the cast was saved: $(ls "$OUT/videos/Screencasts" | tr '\n' ' ')"
  else
    echo "recording running at the end of the cast was not saved"; ok=0
  fi
fi
# kept the PC awake while showing, then let go: suspend (4) reaches the session
# manager through the portal; screen blanking (idle) GTK blocks over Wayland's
# idle-inhibit protocol, straight with the compositor
if grep -qE "^Inhibit .*flags=([4-7]|1[2-5]) " "$OUT/sessionmanager.log" \
   && grep -q "^Uninhibit" "$OUT/sessionmanager.log"; then
  echo "PC kept awake while mirroring, released after"
else
  echo "screen not kept on: $(cat "$OUT/sessionmanager.log")"; ok=0
fi
((ok)) && echo "PASS" || { echo "FAIL"; exit 1; }
