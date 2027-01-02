#!/usr/bin/env bash
# Installs Tail Send for the current user. Run it as yourself, it asks for sudo once.
#   --headless      only receive files (servers, no desktop needed)
#   --no-tray       skip the tray icon
#   --no-open-with  skip the "Open With" entry; Send To and Dolphin still work
set -euo pipefail

HEADLESS=no; TRAY=yes; OPEN_WITH=()
for arg in "$@"; do
  case "$arg" in
    --headless) HEADLESS=yes ;;
    --no-tray) TRAY=no ;;
    --no-open-with) OPEN_WITH=(--no-open-with) ;;
    *) sed -n '2,5p' "$0" | sed 's/^# //'; exit 2 ;;
  esac
done

HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
APP="$DATA/tail-send"
BIN="$HOME/.local/bin"
UNITS="${TAIL_SEND_UNIT_DIR:-/etc/systemd/system}"
ME="$(id -un)"
say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

# ---- checks, before anything is changed
[[ $EUID -ne 0 || -n ${TAIL_SEND_TEST:-} ]] || die "run this as your own user, not with sudo."
command -v tailscale >/dev/null || die "Tailscale isn't installed."
command -v systemctl >/dev/null || die "this needs systemd."
[[ "$HOME$DATA" != *[\"\\%\$]* ]] || die "your home folder's path has characters that systemd can't take."
if [[ $HEADLESS == no ]]; then
  /usr/bin/python3 -c 'import gi; gi.require_version("Gtk","3.0"); from gi.repository import Gtk' 2>/dev/null \
    || die "GTK for Python is missing. Run: sudo apt install python3-gi gir1.2-gtk-3.0"
fi
tailscale status >/dev/null 2>&1 || die "Tailscale isn't connected. Run: sudo tailscale up"

# Tailscale keeps incoming files in <state>/files/<login>-uid-<id>. Same rule as its source.
INBOX="$(tailscale status --json | /usr/bin/python3 -c '
import json, sys
s = json.load(sys.stdin)
uid = s["Self"]["UserID"]
login = s["User"][str(uid)]["LoginName"]
print("/var/lib/tailscale/files/%s-uid-%d" % (login.replace("@", "-"), uid))')" \
  || die "couldn't work out where Tailscale keeps incoming files. Is this a tagged device? Taildrop doesn't work on those."

# ---- program files
say "Copying the program"
mkdir -p "$APP/tailsend" "$APP/icons" "$BIN" "$CONFIG/tail-send"
install -m 755 "$HERE/tail-send" "$HERE/tail-receive" "$HERE/tail-send-tray" "$APP/"
install -m 644 "$HERE"/tailsend/*.py "$APP/tailsend/"
(cd "$APP" && /usr/bin/python3 -m tailsend.icons "$APP/icons")
install -m 755 "$HERE/uninstall.sh" "$APP/"
ln -sf "$APP/tail-send" "$BIN/tail-send"

# ---- menus
if [[ $HEADLESS == no ]]; then
  say "Adding menu entries"
  (cd "$APP" && /usr/bin/python3 -m tailsend.openwith add "$APP/tail-send" "${OPEN_WITH[@]}")

  mkdir -p "$DATA/Thunar/sendto"
  cat > "$DATA/Thunar/sendto/tail-send.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Tail Send
Icon=$APP/icons/tail-send-app.svg
Exec="$APP/tail-send" %F
EOF

  # KDE moved these in Frameworks 5.85. Installing both would show the entry twice.
  MENUS="$DATA/kio/servicemenus"
  if command -v dolphin >/dev/null; then
    version="$(QT_QPA_PLATFORM=offscreen dolphin --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -n1 || true)"
    if [[ -n $version && "$(printf '%s\n21.08\n' "$version" | sort -V | head -n1)" == "$version" && $version != 21.08 ]]; then
      MENUS="$DATA/kservices5/ServiceMenus"
    fi
  fi
  mkdir -p "$MENUS"
  cat > "$MENUS/tail-send.desktop" <<EOF
[Desktop Entry]
Type=Service
X-KDE-ServiceTypes=KonqPopupMenu/Plugin
MimeType=all/allfiles;inode/directory;
Actions=tailSend;
X-KDE-Priority=TopLevel

[Desktop Action tailSend]
Name=Tail Send
Icon=$APP/icons/tail-send-app.svg
Exec="$APP/tail-send" %F
EOF
  chmod +x "$MENUS/tail-send.desktop"   # KDE ignores user menus that aren't executable
fi

# ---- tray icon, also in the applications menu so that it can be started again after Quit
pkill -u "$(id -u)" -f "$APP/tail-send-tray" 2>/dev/null || true
if [[ $HEADLESS == no && $TRAY == yes ]]; then
  mkdir -p "$CONFIG/autostart" "$DATA/applications"
  cat > "$DATA/applications/tail-send-tray.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Tail Send Tray
Comment=Your Tailscale devices and received files, in the panel
Exec="$APP/tail-send-tray"
Icon=$APP/icons/tail-send-sky-7.svg
Terminal=false
Categories=Network;
EOF
  cp "$DATA/applications/tail-send-tray.desktop" "$CONFIG/autostart/"
else
  rm -f "$CONFIG/autostart/tail-send-tray.desktop" "$DATA/applications/tail-send-tray.desktop"
fi

# ---- the part that needs root
say "Setting up receiving (this needs sudo)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
cat > "$TMP/tail-receive.path" <<EOF
[Unit]
Description=Watch for incoming Taildrop files

[Path]
DirectoryNotEmpty=${INBOX//%/%%}

[Install]
WantedBy=multi-user.target
EOF
cat > "$TMP/tail-receive.service" <<EOF
[Unit]
Description=Save incoming Taildrop files for $ME
After=tailscaled.service
# It starts once per batch of files, so many starts in a row are normal.
StartLimitIntervalSec=0

[Service]
User=$ME
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus XDG_RUNTIME_DIR=/run/user/$(id -u)
ExecStart=/usr/bin/python3 "$APP/tail-receive"
EOF

OLD_OPERATOR="$(sudo tailscale debug prefs 2>/dev/null | sed -n 's/.*"OperatorUser": *"\([^"]*\)".*/\1/p' | head -n1)"
if [[ "$OLD_OPERATOR" != "$ME" ]]; then
  [[ -z "$OLD_OPERATOR" ]] || say "Tailscale's operator changes from $OLD_OPERATOR to $ME"
  printf '%s\n' "$OLD_OPERATOR" > "$CONFIG/tail-send/previous-operator"
  sudo tailscale set --operator="$ME"
fi
sudo install -m 644 "$TMP/tail-receive.path" "$TMP/tail-receive.service" "$UNITS/"
sudo systemctl daemon-reload
sudo systemctl enable tail-receive.path
sudo systemctl restart tail-receive.path

if [[ $HEADLESS == no && $TRAY == yes && -n ${DISPLAY:-} ]]; then
  setsid "$APP/tail-send-tray" >/dev/null 2>&1 < /dev/null &
fi

say "Done."
if [[ $HEADLESS == no ]]; then
  echo "Restart your file managers to see the menu entries: thunar -q; killall dolphin"
fi
echo "Received files go to: $(cd "$APP" && /usr/bin/python3 -c 'from tailsend import core; print(core.download_dir())')"
