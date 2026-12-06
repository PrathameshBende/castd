# Sourced by tools/e2e_headless.sh when TRUST=1: "Always Allow" in the prompt
# makes a phone trusted; trusted phones connect without asking, other phones
# still get the prompt, and nobody connects while the screen is locked.

notes() {  # titles of the castd notifications in the tray
  shell_eval "JSON.stringify(E2EMain.messageTray.getSources().flatMap(s => s.notifications).map(n => n.title))"
}
click() {
  shell_eval "(() => { const n = E2EMain.messageTray.getSources().flatMap(s => s.notifications).find(n => n.actions.some(a => a.label === '$1')); if (!n) return 'no prompt'; n.actions.find(a => a.label === '$1').activate(); return n.title; })()"
}
cast() {  # cast <log> <name> [dummy_phone args]
  local log="$1" name="$2"; shift 2
  python3 "$REPO/tools/dummy_phone.py" --port "$RTSP_PORT" --mode 720p30 --name "$name" \
    --duration 3 --keepalive 8 "$@" > "$OUT/$log" 2>&1 &
  phone=$!; pids+=($phone)
}
trusted() { gsettings get org.gnome.shell.extensions.castd trusted-devices; }

echo "== first cast: Always Allow"
cast t1.log "Dummy Phone"
wait_for 10 state_is request || fail "no request"
[[ "$(click 'Always Allow')" == *"Dummy Phone wants to share"* ]] || fail "no Always Allow in the prompt"
wait "$phone" || fail "first cast failed (t1.log)"
[[ "$(trusted)" == "['Dummy Phone']" ]] || fail "not remembered: $(trusted)"
wait_for 6 state_is idle || fail "not idle"
echo "  ok: Dummy Phone is trusted: $(trusted)"

echo "== second cast: no prompt"
seen_prompt=0
cast t2.log "Dummy Phone"
for _ in $(seq 40); do
  [[ "$(notes)" == *"wants to share"* ]] && seen_prompt=1
  state_is mirroring && break; sleep 0.25
done
state_is mirroring || fail "trusted phone did not connect by itself (state $(prop State))"
((seen_prompt == 0)) || fail "a prompt was shown for a trusted phone"
[[ "$(notes)" == *"Dummy Phone is sharing its screen"* ]] || fail "no 'is sharing' notice: $(notes)"
wait "$phone" || fail "second cast failed (t2.log)"
wait_for 6 state_is idle || fail "not idle"
echo "  ok: connected without asking, with a notice"

echo "== an unknown phone still asks"
cast t3.log "Other Phone" --accept-timeout 6
wait_for 10 state_is request || fail "unknown phone was not prompted (state $(prop State))"
[[ "$(click Decline)" == *"Other Phone wants to share"* ]] || fail "prompt title"
wait "$phone" && fail "declined phone connected anyway"
wait_for 6 state_is idle || fail "not idle"
echo "  ok: Other Phone prompted and declined"

echo "== locked screen: even a trusted phone is declined"
shell_eval "E2EMain.screenShield.lock(false)" >/dev/null
locked() { [[ "$(shell_eval 'E2EMain.sessionMode.isLocked')" == true ]]; }
wait_for 5 locked || fail "could not lock the test screen"
cast t4.log "Dummy Phone" --accept-timeout 6
wait "$phone" && fail "trusted phone connected while the screen was locked"
grep -q "castd never connected" "$OUT/t4.log" || fail "unexpected phone result (t4.log)"
state_is idle || fail "not idle while locked (state $(prop State))"
echo "  ok: declined while locked"
echo "PASS: trusted phones"
exit 0
