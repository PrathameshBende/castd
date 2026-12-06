#!/usr/bin/env bash
# castd installer for Fedora GNOME. Re-run any time to update.
#   ./setup.sh               install or update
#   ./setup.sh --uninstall   remove castd (screenshots and recordings stay)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HOME/.local/share/castd/app"
SCHEMA_DIR="$HOME/.local/share/glib-2.0/schemas"
UNIT_DIR="$HOME/.config/systemd/user"
POLICY="/etc/dbus-1/system.d/castd-$USER.conf"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
EXT_UUID="castd@local"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

if [[ "${1:-}" == "--uninstall" ]]; then
  say "Stopping the castd service"
  systemctl --user disable --now castd.service 2>/dev/null || true
  rm -f "$UNIT_DIR/castd.service"
  systemctl --user daemon-reload 2>/dev/null || true
  say "Removing the GNOME Shell extension"
  gnome-extensions disable "$EXT_UUID" 2>/dev/null || true
  rm -rf "$EXT_DIR"
  say "Removing castd from $APP_DIR"
  rm -rf "$APP_DIR"
  rmdir "$(dirname "$APP_DIR")" 2>/dev/null || true
  if [[ -f "$SCHEMA_DIR/org.gnome.shell.extensions.castd.gschema.xml" ]]; then
    rm -f "$SCHEMA_DIR/org.gnome.shell.extensions.castd.gschema.xml"
    glib-compile-schemas "$SCHEMA_DIR" 2>/dev/null || true
  fi
  if [[ -f "$POLICY" ]]; then
    say "Removing the Wi-Fi Direct permission (needs sudo)"
    sudo rm -f "$POLICY"
    sudo systemctl reload dbus-broker.service 2>/dev/null || sudo systemctl reload dbus.service || true
  fi
  ans=n
  [[ -t 0 ]] && read -rp "Also forget castd's settings (display name, trusted phones)? [y/N] " ans
  if [[ "${ans:-n}" =~ ^[Yy] ]]; then
    dconf reset -f /org/gnome/shell/extensions/castd/ 2>/dev/null || true
    say "Settings forgotten"
  fi
  say "castd is removed. Screenshots and recordings in Pictures/Screenshots and Videos/Screencasts stay."
  exit 0
fi

# ---- 1. dependencies ------------------------------------------------------
# GStreamer element -> Fedora package that provides it
declare -A NEED=(
  [udpsrc]=gstreamer1-plugins-good
  [rtpmp2tdepay]=gstreamer1-plugins-good
  [tsdemux]=gstreamer1-plugins-bad-free
  [h264parse]=gstreamer1-plugins-bad-free
  [gtk4paintablesink]=gstreamer1-plugin-gtk4
  [glupload]=gstreamer1-plugins-base
  [aacparse]=gstreamer1-plugins-good
  [fdkaacdec]=gstreamer1-plugins-bad-free
)
missing=()
command -v gst-inspect-1.0 >/dev/null || missing+=(gstreamer1)
python3 -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Gst","1.0")' 2>/dev/null \
  || missing+=(python3-gobject gtk4)
for el in "${!NEED[@]}"; do
  gst-inspect-1.0 "$el" >/dev/null 2>&1 || missing+=("${NEED[$el]}")
done
if ! gst-inspect-1.0 nvh264dec >/dev/null 2>&1 && ! gst-inspect-1.0 vah264dec >/dev/null 2>&1 \
   && ! gst-inspect-1.0 openh264dec >/dev/null 2>&1; then
  missing+=(gstreamer1-plugin-openh264)
fi
if ((${#missing[@]})); then
  mapfile -t missing < <(printf '%s\n' "${missing[@]}" | sort -u)
  say "Missing packages: ${missing[*]}"
  read -rp "Install them with dnf? [Y/n] " ans
  [[ "${ans:-y}" =~ ^[Yy] ]] && sudo dnf install -y "${missing[@]}"
fi

# ---- 2. app files ---------------------------------------------------------
say "Installing castd to $APP_DIR"
mkdir -p "$APP_DIR"
rm -rf "$APP_DIR/castd"
cp -r "$REPO_DIR/castd" "$REPO_DIR/castd-daemon.py" "$APP_DIR/"
[[ -f "$REPO_DIR/README.md" ]] && cp "$REPO_DIR/README.md" "$APP_DIR/"
find "$APP_DIR" -name __pycache__ -prune -exec rm -rf {} +

# ---- 3. settings schema (shared by the daemon and the GNOME extension) ----
mkdir -p "$SCHEMA_DIR"
cp "$REPO_DIR/data/org.gnome.shell.extensions.castd.gschema.xml" "$SCHEMA_DIR/"
glib-compile-schemas "$SCHEMA_DIR"

# ---- 4. permission to use wpa_supplicant's Wi-Fi Direct API ---------------
policy_tmp="$(mktemp)"
sed "s|@USER@|$USER|g" "$REPO_DIR/data/castd-dbus.conf" > "$policy_tmp"
if ! cmp -s "$policy_tmp" "$POLICY" 2>/dev/null; then
  say "Allowing $USER to use Wi-Fi Direct (needs sudo once)"
  sudo install -m 0644 "$policy_tmp" "$POLICY"
  sudo systemctl reload dbus-broker.service 2>/dev/null || sudo systemctl reload dbus.service || true
fi
rm -f "$policy_tmp"
# Clean up the group-based setup from earlier versions.
if [[ -f /etc/dbus-1/system.d/castd.conf ]]; then
  sudo rm -f /etc/dbus-1/system.d/castd.conf
  getent group castd >/dev/null && sudo groupdel castd 2>/dev/null || true
fi

# ---- 5. Wi-Fi radio --------------------------------------------------------
if [[ "$(nmcli radio wifi)" != "enabled" ]]; then
  read -rp "Wi-Fi is off; castd needs it on (no network has to be joined). Turn it on? [Y/n] " ans
  [[ "${ans:-y}" =~ ^[Yy] ]] && nmcli radio wifi on
fi

# ---- 6. GNOME Shell extension (Quick Settings toggle, connection prompts) ----
say "Installing the GNOME Shell extension"
ext_new=0
[[ -d "$EXT_DIR" ]] || ext_new=1
rm -rf "$EXT_DIR"
mkdir -p "$EXT_DIR/schemas"
cp "$REPO_DIR/$EXT_UUID/"*.js "$REPO_DIR/$EXT_UUID/metadata.json" "$EXT_DIR/"
cp "$REPO_DIR/data/org.gnome.shell.extensions.castd.gschema.xml" "$EXT_DIR/schemas/"
glib-compile-schemas "$EXT_DIR/schemas"
# A running Shell only knows extensions it saw at login; for a new one, put it
# in the enabled list so it loads at the next login.
if ! gnome-extensions enable "$EXT_UUID" 2>/dev/null; then
  python3 - "$EXT_UUID" <<'PY'
import sys
from gi.repository import Gio
s = Gio.Settings.new("org.gnome.shell")
uuid = sys.argv[1]
on = s.get_strv("enabled-extensions")
if uuid not in on:
    s.set_strv("enabled-extensions", on + [uuid])
off = s.get_strv("disabled-extensions")
if uuid in off:
    s.set_strv("disabled-extensions", [u for u in off if u != uuid])
PY
fi

# ---- 7. background service ---------------------------------------------------
say "Installing the systemd user service"
mkdir -p "$UNIT_DIR"
sed "s|@APP_DIR@|$APP_DIR|g" "$REPO_DIR/data/castd.service" > "$UNIT_DIR/castd.service"
systemctl --user daemon-reload
systemctl --user enable castd.service >/dev/null
systemctl --user restart castd.service
name="$(gsettings get org.gnome.shell.extensions.castd device-name 2>/dev/null | tr -d "'")"
[[ -z "$name" ]] && name="$(hostnamectl --pretty 2>/dev/null)"
[[ -z "$name" ]] && name="$(hostname -s)"
say "castd is running. Open Cast on your phone and look for \"$name\"."
say "Logs: journalctl --user -u castd -f"
if ((ext_new)); then
  warn "Log out and back in once to load the GNOME extension (Wayland can't reload the Shell)."
  warn "Until then castd accepts phones without asking."
fi
