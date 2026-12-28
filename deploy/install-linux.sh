#!/usr/bin/env bash
# Install the Agent Console bridge as a systemd --user service on the Linux server (step B5).
#
#   deploy/install-linux.sh [--config-src DIR] [--update-unit]
#
# What it does (idempotent, no sudo, never overwrites a config):
#   1. Creates ~/.config/agent-console/ (0700) if absent.
#   2. For bridge.json, devices.json, departments.json and notify.json: copies the file from
#      DIR (default: the repo's bridge/examples/*.example.json, placeholders only) with mode
#      0600, ONLY if the target does not exist yet. Existing files are left untouched.
#   3. Creates ~/.local/state/agent-console/ (0700) if absent.
#   4. Copies deploy/systemd/console-bridge.service into ~/.config/systemd/user/. If a
#      different copy is already there it stops, unless --update-unit is given (then the old
#      copy is kept as console-bridge.service.bak-<time>).
#   5. Prints the next manual steps. It does NOT run daemon-reload, enable, start or linger.
#
# Undo: deploy/uninstall-linux.sh (keeps configs and state). Deploy notes: README.md.
set -euo pipefail

usage() { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; }

config_src=""
update_unit=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --config-src) [ "$#" -ge 2 ] || { echo "install-linux: --config-src needs a folder" >&2; exit 2; }
                  config_src="$2"; shift 2 ;;
    --update-unit) update_unit=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install-linux: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -eq 0 ]; then
  echo "install-linux: run this as the bridge's own user, not as root" >&2
  exit 1
fi

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
expected_repo="$HOME/projects/agent-console"
if [ "$repo" != "$(cd "$expected_repo" 2>/dev/null && pwd -P || echo "$expected_repo")" ]; then
  echo "install-linux: the unit expects the repo at $expected_repo, but this script is in $repo" >&2
  exit 1
fi

unit_src="$repo/deploy/systemd/console-bridge.service"
wait_helper="$repo/deploy/wait-for-vpn.py"
for f in "$unit_src" "$wait_helper" "$repo/bridge/console_bridge/__main__.py"; do
  [ -f "$f" ] || { echo "install-linux: missing $f" >&2; exit 1; }
done

if [ -z "$config_src" ]; then
  config_src="$repo/bridge/examples"
  suffix=".example.json"
else
  suffix=".json"
  [ -d "$config_src" ] || { echo "install-linux: no such folder: $config_src" >&2; exit 1; }
fi

umask 077
conf_dir="$HOME/.config/agent-console"
state_dir="$HOME/.local/state/agent-console"
unit_dir="$HOME/.config/systemd/user"
unit_dst="$unit_dir/console-bridge.service"

# 1. Config folder.
if [ ! -d "$conf_dir" ]; then
  mkdir -p -m 0700 "$conf_dir"
  echo "created $conf_dir (0700)"
else
  mode="$(stat -c %a "$conf_dir")"
  [ "$mode" = "700" ] || echo "WARNING: $conf_dir is mode $mode; expected 700 (left as it is)"
fi

# 2. Config files, only if absent.
for name in bridge devices departments notify; do
  src="$config_src/$name$suffix"
  dst="$conf_dir/$name.json"
  if [ -e "$dst" ]; then
    echo "kept     $dst (already exists, not overwritten)"
  elif [ -f "$src" ]; then
    install -m 0600 "$src" "$dst"
    echo "created  $dst (from $src)"
  else
    echo "WARNING: $src not found; $dst not created"
  fi
done

# 3. State folder.
if [ ! -d "$state_dir" ]; then
  mkdir -p -m 0700 "$state_dir"
  echo "created $state_dir (0700)"
fi

# 4. The unit.
mkdir -p "$unit_dir"
if [ -f "$unit_dst" ] && cmp -s "$unit_src" "$unit_dst"; then
  echo "kept     $unit_dst (already up to date)"
elif [ -f "$unit_dst" ] && [ "$update_unit" -ne 1 ]; then
  echo "install-linux: $unit_dst differs from the repo copy; not overwritten." >&2
  echo "  see: diff $unit_dst $unit_src" >&2
  echo "  then re-run with --update-unit to replace it (the old copy is kept as .bak-<time>)" >&2
  exit 1
else
  if [ -f "$unit_dst" ]; then
    backup="$unit_dst.bak-$(date +%Y%m%d-%H%M%S)"
    cp -p "$unit_dst" "$backup"
    echo "saved    $backup"
  fi
  install -m 0644 "$unit_src" "$unit_dst"
  echo "installed $unit_dst"
fi

# 5. Next steps (manual; see README.md).
cat <<EOF

Nothing was started. Next steps (undo: deploy/uninstall-linux.sh):
EOF
placeholders="$(grep -lE '<[A-Z_]+>|nEXAMPLE[0-9]CNTRL|@example\.com|\.example\.' "$conf_dir"/*.json 2>/dev/null || true)"
if [ -n "$placeholders" ]; then
  echo "  0. These configs still hold PLACEHOLDERS. Fill them in first (check-config will refuse most):"
  printf '       %s\n' $placeholders
fi
cat <<EOF
  1. Check the config:
       PYTHONPATH=$repo/bridge python3 -m console_bridge check-config --config $conf_dir/bridge.json
  2. Linger, so the service runs with nobody logged in (may need sudo):
       loginctl enable-linger \$USER
  3. Load and start:
       systemctl --user daemon-reload
       systemctl --user enable --now console-bridge.service
  4. Check:
       systemctl --user status console-bridge.service
       journalctl --user -u console-bridge.service -n 50
       ss -ltn   (only the vpn address on the bridge port)
EOF
