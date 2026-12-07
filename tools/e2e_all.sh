#!/usr/bin/env bash
# Run every end-to-end scenario (tools/e2e_headless.sh) and the unit tests, and
# print a summary. Takes about 12 minutes. Logs: $OUT/<scenario>/ (default: a
# new temp dir).   tools/e2e_all.sh [scenario...]
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${OUT:-$(mktemp -d /tmp/castd-e2e-all.XXXXXX)}"; mkdir -p "$OUT"
declare -A SCENARIOS=(
  [cast-1080p60]="MODE=1080p60 DURATION=10"
  [cast-640x480]="MODE=640x480p60 DURATION=8"
  [decline]="ANSWER=decline"
  [phone-gives-up]="ANSWER=none"
  [radio-off-on]="RADIO=1"
  [wifi-stack]="WIFI=fake"
  [tablet]="TABLET=1 DURATION=10"
  [lpcm-audio]="AUDIO=lpcm MODE=720p30 DURATION=10"
  [control-uibc]="CONTROL=1"
  [control-adb]="CONTROL=adb"
  [control-uibc-over-adb]="CONTROL=adb UIBC_TOO=1"
  [trusted-phones]="TRUST=1"
  [settings-window]="PREFS=1"
  [screenshot-record]="RECORD=1"
  [delay]="DELAY=1 MODE=720p30 DURATION=30"
  [delay-controlling]="DELAY=1 CONTROL=adb MODE=720p30 DURATION=30"
)
ORDER=(cast-1080p60 cast-640x480 decline phone-gives-up radio-off-on wifi-stack tablet
       lpcm-audio control-uibc control-adb control-uibc-over-adb
       trusted-phones settings-window screenshot-record delay
       delay-controlling)
(($#)) && ORDER=("$@")
results=()
if python3 -m pytest -q "$REPO/tests" > "$OUT/unit.txt" 2>&1; then
  results+=("PASS  unit tests: $(tail -1 "$OUT/unit.txt")")
else
  results+=("FAIL  unit tests (see $OUT/unit.txt)")
fi
for name in "${ORDER[@]}"; do
  start=$(date +%s)
  env ${SCENARIOS[$name]} OUT="$OUT/$name" timeout 300 "$REPO/tools/e2e_headless.sh" \
    > "$OUT/$name.txt" 2>&1
  status=$?
  secs=$(( $(date +%s) - start ))
  extra=""
  [[ $name == delay* ]] && extra=" — $(grep -iE "median" "$OUT/$name.txt" | tail -1)"
  if ((status == 0)); then
    results+=("PASS  $name (${secs}s)$extra")
  else
    results+=("FAIL  $name (${secs}s): $(grep -E "FAIL|!!" "$OUT/$name.txt" | head -1)")
  fi
  echo "${results[-1]}"
done
echo; printf '%s\n' "${results[@]}"; echo "logs: $OUT"
! printf '%s\n' "${results[@]}" | grep -q '^FAIL'
