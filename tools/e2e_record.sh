# Sourced by tools/e2e_headless.sh when RECORD=1: Ctrl+S saves a screenshot of the
# phone's screen, Ctrl+R records; a recording still running when the phone stops
# casting is saved too. Files go to $OUT/pictures and $OUT/videos (user-dirs.dirs).

win="global.get_window_actors().map(a => a.meta_window).find(w => w.get_title().endsWith('Dummy Phone'))"
shell_eval "E2EMain.overview.hide()" >/dev/null; sleep 1
shell_eval "$win.activate(global.get_current_time())" >/dev/null; sleep 0.5
inp() { shell_eval "E2EInput.$1" >/dev/null; sleep 0.2; }
inp "key(0xffe1)"; sleep 0.5                               # warm up the keyboard
logged() { grep -q "$1" "$OUT/daemon.log"; }

inp "ctrl(0x73)"                                           # Ctrl+S
wait_for 5 logged "screenshot saved: $OUT/pictures/Screenshots/Dummy Phone " \
  || fail "no screenshot (daemon.log)"
png="$(ls "$OUT"/pictures/Screenshots/*.png | head -1)"
python3 - "$png" <<'PY' || fail "bad screenshot $png"
import sys
import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf
p = GdkPixbuf.Pixbuf.new_from_file(sys.argv[1])
px = p.get_pixels()
values = set(px[i] for i in range(0, len(px), 997))
print(f"  ok: screenshot {p.get_width()}x{p.get_height()}, {len(values)} distinct sample values")
sys.exit(0 if (p.get_width(), p.get_height()) == (1280, 720) and len(values) > 3 else 1)
PY

idr_before=$(grep -c "request keyframe" "$OUT/daemon.log" || true)
inp "ctrl(0x72)"                                           # Ctrl+R: start
wait_for 5 logged "recording to $OUT/videos/Screencasts/" || fail "recording did not start"
[[ "$(shell_eval "$win.get_title()")" == '"● Dummy Phone"' ]] || fail "no recording mark in the title"
sleep 5
inp "ctrl(0x72)"                                           # Ctrl+R: stop
wait_for 15 logged "recording saved: .*\.mp4" || fail "recording not saved (daemon.log)"
mp4="$(ls "$OUT"/videos/Screencasts/*.mp4 | head -1)"
python3 - "$mp4" <<'PY' || fail "bad recording $mp4"
import sys
import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstPbutils", "1.0")
from gi.repository import Gst, GstPbutils
Gst.init(None)
info = GstPbutils.Discoverer.new(10 * Gst.SECOND).discover_uri(Gst.filename_to_uri(sys.argv[1]))
secs = info.get_duration() / Gst.SECOND
v = info.get_video_streams()
a = info.get_audio_streams()
vcaps = v[0].get_caps().to_string() if v else ""
acaps = a[0].get_caps().to_string() if a else ""
print(f"  recording: {secs:.1f} s, video {v[0].get_width() if v else 0}x"
      f"{v[0].get_height() if v else 0} {vcaps.split(',')[0]}, audio {acaps.split(',')[0]}")
ok = (4 <= secs <= 8 and v and v[0].get_width() == 1280 and "video/x-h264" in vcaps
      and "audio/mpeg" in acaps)
sys.exit(0 if ok else 1)
PY
[[ ! -e "${mp4%.mp4}.ts" ]] || fail "temporary .ts left behind"
echo "  ok: recording $(basename "$mp4") is a valid MP4"

inp "ctrl(0x72)"                                           # a second one, left running
wait_for 5 logged "recording to .*" || fail "second recording did not start"
echo "  recording while the phone stops casting…"
