#!/usr/bin/env bash
# Remove the Agent Console bridge's systemd --user service from the Linux server (undo of install-linux.sh).
#
#   deploy/uninstall-linux.sh
#
# Stops and disables console-bridge.service, removes ~/.config/systemd/user/console-bridge.service,
# and reloads the user manager. Idempotent, no sudo.
# KEPT on purpose: ~/.config/agent-console/ (configs, device list), ~/.local/state/agent-console/
# (audit log, journal, search index), any console-bridge.service.bak-* copies, and linger.
# Linger is undone separately, and only if nothing else needs it: loginctl disable-linger $USER
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  echo "uninstall-linux: run this as the bridge's own user, not as root" >&2
  exit 1
fi

unit="console-bridge.service"
unit_dst="$HOME/.config/systemd/user/$unit"

if systemctl --user is-active --quiet "$unit"; then
  systemctl --user stop "$unit"
  echo "stopped  $unit"
else
  echo "not running: $unit"
fi

if systemctl --user is-enabled --quiet "$unit" 2>/dev/null; then
  systemctl --user disable "$unit"
  echo "disabled $unit"
else
  echo "not enabled: $unit"
fi

if [ -f "$unit_dst" ]; then
  rm -f -- "$unit_dst"
  echo "removed  $unit_dst"
else
  echo "no unit file at $unit_dst"
fi

systemctl --user daemon-reload
systemctl --user reset-failed "$unit" 2>/dev/null || true

cat <<EOF

Done. Kept: $HOME/.config/agent-console/ and $HOME/.local/state/agent-console/.
Check: systemctl --user status $unit   (should say it could not be found)
       ss -ltn                         (nothing on the bridge port)
EOF
