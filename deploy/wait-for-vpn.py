"""Wait until the bridge's listen address is on a local interface (ExecStartPre helper).

    python3 -I wait-for-vpn.py --config ~/.config/agent-console/bridge.json [--timeout 180]

A systemd --user unit cannot order itself after tailscaled.service, so the bridge unit runs
this first. It reads `listen_host` from the bridge config and polls `ip -j addr show` until
that address appears, then exits 0. It exits 1 on timeout or when the config cannot be read
(the unit's Restart= then retries). It binds and listens on nothing. Standard library only.
"""
import argparse
import json
import os
import subprocess
import sys
import time


def local_addresses(ip_bin="ip"):
    """Return the set of addresses on this host's interfaces (empty set if `ip` fails)."""
    try:
        out = subprocess.run([ip_bin, "-j", "addr", "show"], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if out.returncode != 0:
        return set()
    try:
        data = json.loads(out.stdout or "[]")
    except ValueError:
        return set()
    addrs = set()
    for iface in data if isinstance(data, list) else []:
        for info in iface.get("addr_info", []) if isinstance(iface, dict) else []:
            local = info.get("local") if isinstance(info, dict) else None
            if isinstance(local, str):
                addrs.add(local)
    return addrs


def read_listen_host(path):
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        data = json.load(f)
    host = data.get("listen_host") if isinstance(data, dict) else None
    if not isinstance(host, str) or not host:
        raise ValueError("listen_host is missing")
    return host


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--config", required=True)
    p.add_argument("--timeout", type=float, default=180.0)
    p.add_argument("--interval", type=float, default=2.0)
    args = p.parse_args(argv)
    try:
        host = read_listen_host(args.config)
    except (OSError, ValueError) as e:
        print("wait-for-vpn: cannot read listen_host from %s: %s" % (args.config, e),
              file=sys.stderr)
        return 1
    deadline = time.monotonic() + max(0.0, args.timeout)
    waited = False
    while True:
        if host in local_addresses():
            if waited:
                print("wait-for-vpn: %s is up" % host, file=sys.stderr)
            return 0
        if time.monotonic() >= deadline:
            print("wait-for-vpn: %s did not appear within %.0f s (is tailscaled up?)"
                  % (host, args.timeout), file=sys.stderr)
            return 1
        if not waited:
            print("wait-for-vpn: waiting for %s" % host, file=sys.stderr)
            waited = True
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
