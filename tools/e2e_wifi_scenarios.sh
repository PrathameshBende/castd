# Sourced by tools/e2e_headless.sh when WIFI=fake: the real castd daemon (not
# --dev) against the dummy Wi-Fi stack (tools/fake_wifi.py + tools/fakebin/nmcli)
# on a private "system" bus, with tools/dummy_phone.py as the phone at 127.0.0.1.
# Uses the helpers of e2e_headless.sh (shell_eval, wait_for, prop, state_is, fail).

SYSBUS_FILE="$OUT/sysbus"; rm -f "$SYSBUS_FILE"
dbus-daemon --session --nofork --print-address=1 > "$SYSBUS_FILE" 2>"$OUT/sysbus.log" & pids+=($!)
wait_for 5 grep -q "^unix:" "$SYSBUS_FILE" || fail "could not start the private system bus"
SYSBUS="$(head -1 "$SYSBUS_FILE")"
fakeenv=(env DBUS_SYSTEM_BUS_ADDRESS="$SYSBUS" CASTD_FAKE_WIFI=1
         CASTD_FAKE_NMCLI_LOG="$OUT/nmcli.log" PATH="$REPO/tools/fakebin:$PATH")

"${fakeenv[@]}" python3 "$REPO/tools/fake_wifi.py" > "$OUT/fakewifi.log" 2>&1 & pids+=($!)
fw() { "${fakeenv[@]}" gdbus call --system --dest local.castd.FakeWifi \
         --object-path /local/castd/FakeWifi --method "local.castd.FakeWifi.$1" "${@:2}"; }
wait_for 5 fw Get || fail "fake Wi-Fi did not start"
fw_get() { fw Get | python3 -c "import sys,json,ast; print(json.loads(ast.literal_eval(sys.stdin.read())[0])['$1'])"; }
calls_since() { fw Calls | python3 -c "import sys,ast; c=ast.literal_eval(sys.stdin.read())[0]; print('\n'.join(c[$1:]))"; }
ncalls() { fw Calls | python3 -c "import sys,ast; print(len(ast.literal_eval(sys.stdin.read())[0]))"; }
EXPECTED_IES="$(cd "$REPO" && python3 -c 'from castd import wfd; print(wfd.device_info_ie().hex())')"
ies_ok() { [[ "$(fw_get wfd_ies)" == "$EXPECTED_IES" ]]; }

"${fakeenv[@]}" CASTD_MUTE=1 WAYLAND_DISPLAY="$DISPLAY_NAME" GDK_BACKEND=wayland PYTHONUNBUFFERED=1 \
  python3 "$REPO/tools/fake_wifi_daemon.py" --rtp-port "$RTP_PORT" > "$OUT/daemon.log" 2>&1 & pids+=($!)
wait_for 15 grep -q "prompter registered" "$OUT/daemon.log" || fail "extension did not register (daemon.log)"
wait_for 10 state_is idle || fail "castd did not get ready on the fake Wi-Fi (state $(prop State): $(prop Error))"

passed=0
ok() { echo "  ok: $*"; passed=$((passed + 1)); }
phone() {  # phone <log> <dummy_phone args...>  (listens where castd connects: 127.0.0.1:7236)
  local log="$1"; shift
  python3 "$REPO/tools/dummy_phone.py" --no-request --port 7236 --keepalive 8 "$@" > "$OUT/$log" 2>&1 &
  phone_pid=$!; pids+=($phone_pid)
}
click() {
  shell_eval "(() => { const n = E2EMain.messageTray.getSources().flatMap(s => s.notifications).find(n => n.actions.some(a => a.label === '$1')); if (!n) return 'no prompt'; n.actions.find(a => a.label === '$1').activate(); return n.title; })()"
}
prompt_open() {
  [[ "$(shell_eval "String(E2EMain.messageTray.getSources().flatMap(s => s.notifications).some(n => /wants to share/.test(n.title)))")" == '"true"' ]]
}
no_player() { ! pgrep -f "^[^ ]*python3 -m castd.player_app" >/dev/null; }
request() {  # the phone asks to pair; castd should prompt
  fw PhoneRequest "$1" >/dev/null
  wait_for 5 state_is request || fail "no request state after PhoneRequest (state $(prop State))"
  wait_for 3 prompt_open || fail "no prompt in the shell"
}

echo "== 1. setup: castd configured wpa_supplicant"
ies_ok || fail "Wi-Fi Display IEs not set: $(fw_get wfd_ies)"
[[ "$(fw_get config_methods)" == "virtual_push_button physical_push_button" ]] || fail "push-button pairing not set"
calls_since 0 | grep -q "^Find" || fail "castd never started discovery (Find)"
ok "WFD IEs, device name '$(fw_get device_name)', push-button pairing, discovery on"

echo "== 2. pair, accept, cast, phone stops casting"
phone p2.log --name "Xiaomi 14 Civi" --duration 10 --end teardown
request "Xiaomi 14 Civi"
[[ "$(click Accept)" == *"Xiaomi 14 Civi wants to share"* ]] || fail "prompt title"
wait_for 15 state_is mirroring || fail "never mirroring (state $(prop State); see daemon.log)"
grep -q "wifi-p2p.peer 1a:37:e1:2e:93:cd" "$OUT/nmcli.log" || fail "NM connection not pointed at the phone"
ok "accepted through NetworkManager (fake), group up, RTSP + stream"
wait "$phone_pid" || fail "phone session failed (p2.log)"
wait_for 6 state_is idle || fail "not idle after the phone stopped"
wait_for 3 no_player || fail "player still open"
nm_cleared() { calls_since 0 | grep -q "NM cleared WFDIEs"; }
wait_for 3 nm_cleared || fail "fake NM did not clear the IEs"
wait_for 6 ies_ok || fail "Wi-Fi Display IEs not restored after NM cleared them"
ok "session ended cleanly; advertisement restored after NM cleared it"

echo "== 3. decline"
n=$(ncalls); request "Xiaomi 14 Civi"; click Decline >/dev/null
wait_for 3 state_is idle || fail "not idle after Decline"
calls_since "$n" | grep -q "^RejectPeer" || fail "castd did not reject the peer in wpa_supplicant"
ok "declined: RejectPeer sent, idle"

echo "== 4. phone withdraws while the prompt is open"
request "Xiaomi Pad 6"; fw PhoneWithdraw >/dev/null
wait_for 3 state_is idle || fail "prompt state stuck after DeviceLost"
sleep 0.5; prompt_open && fail "prompt still open after the phone withdrew"
ok "DeviceLost closed the prompt"

echo "== 5. Wi-Fi off mid-cast, back on"
phone p5.log --name "Xiaomi 14 Civi" --duration 0 --end castd
request "Xiaomi 14 Civi"; click Accept >/dev/null
wait_for 15 state_is mirroring || fail "never mirroring"
sleep 2; fw RadioOff >/dev/null
wait_for 5 state_is error || fail "no error state after Wi-Fi off (state $(prop State))"
echo "    castd says: $(prop Error)"
wait_for 5 no_player || fail "player still open after Wi-Fi off"
wait "$phone_pid" || true
sleep 7
state_is error || fail "came back while Wi-Fi was off"
echo "    while off: $(prop Error)"
fw RadioOn >/dev/null
wait_for 12 state_is idle || fail "did not recover after Wi-Fi on (state $(prop State): $(prop Error))"
ies_ok || fail "IEs not set after recovery"
ok "error while off, recovered on the new interface $(fw_get iface)"
phone p5b.log --name "Xiaomi 14 Civi" --duration 6 --end teardown
request "Xiaomi 14 Civi"; click Accept >/dev/null
wait "$phone_pid" || fail "cast after Wi-Fi came back failed (p5b.log)"
wait_for 6 state_is idle || fail "not idle after the second cast"
ok "cast works again after Wi-Fi came back"

echo "== 6. PC goes to sleep mid-cast, wakes"
phone p6.log --name "Xiaomi 14 Civi" --duration 0 --end castd
request "Xiaomi 14 Civi"; click Accept >/dev/null
wait_for 15 state_is mirroring || fail "never mirroring"
sleep 2; n=$(ncalls); fw Sleep true >/dev/null
wait "$phone_pid" || fail "castd did not end the cast with TEARDOWN before sleep (p6.log)"
grep -q "castd ended the session" "$OUT/p6.log" || fail "no TEARDOWN from castd"
wait_for 6 state_is idle || fail "not idle after sleep"
fw Sleep false >/dev/null; sleep 1.5
calls_since "$n" | grep -q "^Find" || fail "discovery not restarted after wake"
ok "cast ended with TEARDOWN before sleep; discoverable again after wake"

echo "== 7. wpa_supplicant restarts"
fw RestartWpa >/dev/null
wait_for 5 state_is error || fail "no error state when wpa_supplicant went away"
wait_for 12 state_is idle || fail "did not recover after wpa_supplicant came back ($(prop Error))"
ies_ok || fail "IEs not set after wpa_supplicant restart"
ok "recovered after wpa_supplicant restart"

echo "== 8. phone drops the Wi-Fi link mid-cast"
phone p8.log --name "Xiaomi 14 Civi" --duration 0 --end castd
request "Xiaomi 14 Civi"; click Accept >/dev/null
wait_for 15 state_is mirroring || fail "never mirroring"
sleep 2; fw PhoneHangup >/dev/null
wait_for 6 state_is idle || fail "not idle after the phone dropped the link"
wait_for 3 no_player || fail "player still open"
wait "$phone_pid" || true
ok "link loss ended the session"

grep -E "Traceback|Error" "$OUT/daemon.log" | grep -vE "Gtk-WARNING|a11y|castd-player" && fail "errors in daemon.log"
echo "PASS: $passed checks against the dummy Wi-Fi stack"
exit 0
