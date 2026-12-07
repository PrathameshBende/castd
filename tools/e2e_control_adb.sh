# Sourced by tools/e2e_headless.sh when CONTROL=adb: the phone doesn't take
# Miracast input, so castd controls it over USB debugging. With UIBC_TOO=1 the
# phone takes both: Miracast input must win, adb only does Home. tools/fakeadb/adb plays
# a 1220x2712 phone and logs every `input` command; a synthetic mouse and keyboard
# use the fullscreen window (1280x800: the upright 324x720 screen, cropped out of
# the 1280x720 stream, fills its height).

if [[ "${UIBC_TOO:-}" == 1 ]]; then
  uibc_on() { grep -q "phone control: connected to 127.0.0.1:17239" "$OUT/daemon.log"; }
  wait_for 8 uibc_on || fail "expected the phone to take the Miracast input offer too"
else
  grep -q "phone control (UIBC): the phone did not take it up" "$OUT/daemon.log" \
    || fail "expected the phone to ignore the Miracast input offer"
fi
adb_on() { grep -q "phone control: via USB debugging (FAKE0001, screen 1220x2712, live touch)" "$OUT/daemon.log"; }
wait_for 8 adb_on || fail "no fallback to USB debugging (daemon.log)"
via="USB debugging"; [[ "${UIBC_TOO:-}" == 1 ]] && via="Miracast input"
active() { grep -q "phone control active ($via)" "$OUT/daemon.log"; }
wait_for 3 active || fail "the window did not switch control on"
low() { grep -q "low delay on: picture shown [1-9][0-9]* ms ahead of the sound" "$OUT/daemon.log"; }
wait_for 5 low || fail "no low-delay picture while controlling"
grep -q "call: connect 127.0.0.1:5555" "$OUT/adb.log" || fail "did not try adb over the phone's address"
[[ "${UIBC_TOO:-}" == 1 ]] || echo "phone control: no Miracast input, using USB debugging (fake phone)"

win="global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Dummy Phone')"
shell_eval "E2EMain.overview.hide()" >/dev/null
sleep 1
shell_eval "(() => { const w = $win; w.make_fullscreen(); w.activate(global.get_current_time()); return 1; })()" >/dev/null
sleep 1
gdbus call --session --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot \
  --method org.gnome.Shell.Screenshot.Screenshot false false "$OUT/control.png" >/dev/null || true
inp() { shell_eval "E2EInput.$1" >/dev/null; sleep 0.15; }
inp "move(1000, 600)"; inp "key(0xffe1)"; sleep 0.5      # warm up the virtual devices

inp "move(640, 400)"; inp "button(true)"; inp "button(false)"            # tap the centre
inp "move(640, 540)"; inp "button(true)"
for y in 500 460 420 380 340; do inp "move(640, $y)"; done; inp "button(false)"  # swipe up
inp "move(300, 400)"; inp "button(true)"; inp "button(false)"            # black bar
inp "move(640, 400)"; inp "button(true, 3)"; inp "button(false, 3)"      # right: Back
inp "button(true, 2)"; inp "button(false, 2)"                            # middle: Home
inp "scroll(true)"; inp "scroll(true)"; sleep 0.6                        # wheel down x2
for kv in 0x68 0x69; do inp "key($kv)"; done; inp "key(0xff0d)"          # h, i, Return
touch "$OUT/adb.log.landscape"                                           # phone rotates
rotated() { grep -q "phone screen now 2712x1220" "$OUT/daemon.log"; }
wait_for 5 rotated || fail "rotation not noticed"
inp "button(true)"; inp "button(false)"                                  # tap centre again
sleep 1

grep "^shell: " "$OUT/adb.log" | sed 's/^/    /'
if [[ "${UIBC_TOO:-}" == 1 ]]; then
  grep -qE "input: touch" "$OUT/phone.log" || fail "no touches over Miracast input"
  [[ "$(grep "^shell: " "$OUT/adb.log" | sed 's/^shell: //')" == "input keyevent 3" ]] \
    || fail "adb should only have sent Home (got the lines above)"
  echo "phone control: Miracast input used although USB debugging works too; Home via adb"
  return 0 2>/dev/null || exit 0
fi
# the drag starts 140 px below the centre: further down the phone when the window
# shows the whole 1280x720 frame (DELAY=1 draws timing squares over the bars)
start=1831; grep -q "phone screen fills 324x720" "$OUT/daemon.log" || start=1883
want=("input motionevent DOWN 610 1356" "input motionevent UP 610 1356"
      "input motionevent DOWN 610 $start" "input motionevent MOVE 610 1" "input motionevent UP 610 1"
      "input keyevent 4" "input keyevent 3" "input swipe 610 1356 610 "
      "input text h" "input text i" "input keyevent 66"
      "input motionevent DOWN 1356 610" "input motionevent UP 1356 610")
got="$(grep "^shell: " "$OUT/adb.log" | sed 's/^shell: //')"
i=0
while IFS= read -r line; do
  [[ $i -lt ${#want[@]} && "$line" == "${want[$i]}"* ]] && i=$((i + 1))
done <<< "$got"
[[ $i -eq ${#want[@]} ]] || fail "expected '${want[$i]}' (got the lines above)"
[[ $(grep -c "^shell: input motionevent DOWN" "$OUT/adb.log") -eq 3 ]] || fail "extra touches (black-bar click?)"
echo "phone control: live taps, drag, Back, Home, scroll, typing and rotation mapped to the phone's screen"

