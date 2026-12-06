# Sourced by tools/e2e_headless.sh when CONTROL=1: drives the mirroring window
# with a synthetic mouse and keyboard in the test shell and checks what the dummy
# phone received over the input back channel (UIBC).
# The window is made fullscreen on the 1280x800 test monitor; the 1280x720 video
# then sits 40 px below the top, so screen (x, y) is video (x, y - 40).

grep -q "phone control (UIBC): the phone has it switched off" "$OUT/daemon.log" \
  || fail "castd did not see the phone's input answer (daemon.log)"
connected() { grep -q "phone control: connected to" "$OUT/daemon.log"; }
wait_for 8 connected || fail "the player never connected for phone control (daemon.log)"
echo "phone control: switched on by the phone mid-cast, player connected"

win="global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Dummy Phone')"
shell_eval "E2EMain.overview.hide()" >/dev/null
sleep 1
shell_eval "(() => { const w = $win; w.make_fullscreen(); w.activate(global.get_current_time()); return w.get_frame_rect().width; })()" >/dev/null
sleep 1.5
inp() { shell_eval "E2EInput.$1" >/dev/null; sleep 0.15; }
# The first event of a new virtual device is lost: warm both up with events that
# don't reach the phone (a move, Shift). Stay clear of the top-left hot corner,
# whose pointer barrier holds the pointer.
inp "move(1000, 600)"; inp "key(0xffe1)"; sleep 0.5

inp "move(640, 400)"; inp "button(true)"                 # press in the middle
for i in 1 2 3 4 5; do inp "move($((640 + 20 * i)), $((400 + 20 * i)))"; done  # drag
inp "button(false)"                                      # release at (740, 500)
inp "move(640, 20)"; inp "button(true)"; inp "button(false)"  # in the black bar: ignored
inp "move(300, 300)"; inp "scroll(true)"; inp "scroll(true)"; inp "scroll(false)"
for kv in 0x68 0x69 0xff0d; do inp "key($kv)"; done     # h, i, Return
sleep 1

ev() { grep -c "input: $1" "$OUT/phone.log" || true; }
grep "input:" "$OUT/phone.log" | sed 's/^[0-9:]* phone: //' | uniq -c | sed 's/^ */    /'
grep -q "input: touch down at 640,360$" "$OUT/phone.log" || fail "press not at video (640,360)"
grep -q "input: touch up at 740,460$" "$OUT/phone.log" || fail "release not at video (740,460)"
[[ $(ev "touch move") -ge 3 ]] || fail "drag: too few touch moves"
[[ $(ev "touch down") -eq 1 ]] || fail "a click in the black bar reached the phone"
[[ $(ev "vertical scroll +1") -eq 2 && $(ev "vertical scroll -1") -eq 1 ]] || fail "scroll"
grep -q "key down 'h'" "$OUT/phone.log" && grep -q "key up 'i'" "$OUT/phone.log" \
  && grep -q "key down '\\\\r' (0x0d)" "$OUT/phone.log" || fail "typing"
echo "phone control: tap/drag mapped to video pixels, black bar ignored, scroll and keys arrive"
