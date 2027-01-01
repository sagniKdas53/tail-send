#!/usr/bin/env bash
# Removes Tail Send and puts back what the installer changed. Received files stay, and so do your
# settings and icon, in case you install it again.
set -uo pipefail
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
UNITS="${TAIL_SEND_UNIT_DIR:-/etc/systemd/system}"
APP="$DATA/tail-send"

[[ $EUID -ne 0 || -n ${TAIL_SEND_TEST:-} ]] || { echo "Run this as your own user, not with sudo." >&2; exit 1; }
pkill -u "$(id -u)" -f "$APP/tail-send-tray" 2>/dev/null
sudo systemctl disable --now tail-receive.path 2>/dev/null
sudo systemctl stop tail-receive.service 2>/dev/null
sudo rm -f "$UNITS/tail-receive.path" "$UNITS/tail-receive.service"
sudo systemctl daemon-reload
if [[ -f "$CONFIG/tail-send/previous-operator" ]]; then
  sudo tailscale set --operator="$(cat "$CONFIG/tail-send/previous-operator")"
fi
if [[ -f "$DATA/applications/tail-send.desktop" ]]; then
  (cd "$APP" && /usr/bin/python3 -m tailsend.openwith remove)
fi
rm -f "$CONFIG/autostart/tail-send-tray.desktop" "$DATA/applications/tail-send-tray.desktop"
rm -f "$DATA/Thunar/sendto/tail-send.desktop" "$DATA/kio/servicemenus/tail-send.desktop" \
      "$DATA/kservices5/ServiceMenus/tail-send.desktop" "$HOME/.local/bin/tail-send"
rm -f "$CONFIG/tail-send/previous-operator" "$CONFIG/tail-send/pinned-defaults.json"
rm -rf "$APP" "${XDG_CACHE_HOME:-$HOME/.cache}/tail-send" \
       "${XDG_STATE_HOME:-$HOME/.local/state}/tail-send"
echo "Tail Send is removed. Your settings are still in $CONFIG/tail-send"
