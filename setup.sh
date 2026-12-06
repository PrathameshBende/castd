#!/usr/bin/env bash
# castd installer for Fedora GNOME. Re-run any time to update.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HOME/.local/share/castd/app"
SCHEMA_DIR="$HOME/.local/share/glib-2.0/schemas"
UNIT_DIR="$HOME/.config/systemd/user"
POLICY=/etc/dbus-1/system.d/castd.conf
GROUP=castd

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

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
relogin=0
if ! cmp -s "$REPO_DIR/data/castd-dbus.conf" "$POLICY" 2>/dev/null \
   || ! getent group "$GROUP" >/dev/null || ! id -nG "$USER" | grep -qw "$GROUP"; then
  say "Setting up Wi-Fi Direct access (needs sudo once)"
  getent group "$GROUP" >/dev/null || sudo groupadd --system "$GROUP"
  if ! id -nG "$USER" | grep -qw "$GROUP"; then
    sudo usermod -aG "$GROUP" "$USER"
    relogin=1
  fi
  sudo install -m 0644 "$REPO_DIR/data/castd-dbus.conf" "$POLICY"
  sudo systemctl reload dbus-broker.service 2>/dev/null || sudo systemctl reload dbus.service || true
fi
# Group membership only applies to new logins.
if ! id -nG | grep -qw "$GROUP"; then relogin=1; fi

# ---- 5. Wi-Fi radio --------------------------------------------------------
if [[ "$(nmcli radio wifi)" != "enabled" ]]; then
  read -rp "Wi-Fi is off; castd needs it on (no network has to be joined). Turn it on? [Y/n] " ans
  [[ "${ans:-y}" =~ ^[Yy] ]] && nmcli radio wifi on
fi

# ---- 6. background service ---------------------------------------------------
say "Installing the systemd user service"
mkdir -p "$UNIT_DIR"
sed "s|@APP_DIR@|$APP_DIR|g" "$REPO_DIR/data/castd.service" > "$UNIT_DIR/castd.service"
systemctl --user daemon-reload
systemctl --user enable castd.service >/dev/null
if ((relogin)); then
  warn "You were added to the '$GROUP' group. Log out and back in; castd then starts automatically."
else
  systemctl --user restart castd.service
  say "castd is running. Open Cast on your phone and look for \"$(hostnamectl --pretty 2>/dev/null || hostname)\"."
  say "Logs: journalctl --user -u castd -f"
fi
