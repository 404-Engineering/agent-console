"""Command line: python3 -m console_bridge [--config PATH] COMMAND [--config PATH]

  serve                         run the bridge on the configured vpn address
  check-config [--probe-whois]  validate the config and device list; print the bind address
                                (--probe-whois: also run one whois of listen_host)
  devices list                  print the device list
  devices add NAME NODE_OR_IP   add a device (a vpn IP is resolved with whois)
  devices remove NAME           remove a device

There is no flag to bind to loopback or any non-vpn address.
"""
import argparse
import ipaddress
import sys

from .config import ConfigError, check_bind_address, is_valid_node_id, load_config
from .devices import DeviceListError, add_device, load_devices, remove_device
from .whois import WhoisError, client_from_config, describe as describe_whois


def _parser():
    p = argparse.ArgumentParser(prog="console-bridge",
                                description="Agent Console bridge (vpn only)")
    p.add_argument("--config", metavar="PATH", default=None,
                   help="config file (default ~/.config/agent-console/bridge.json)")
    sub = p.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the bridge")
    serve.add_argument("--config", dest="config_sub", metavar="PATH", default=None)
    chk = sub.add_parser("check-config", help="validate config and print the bind address")
    chk.add_argument("--config", dest="config_sub", metavar="PATH", default=None)
    chk.add_argument("--probe-whois", action="store_true",
                     help="also run one whois lookup of listen_host through the configured "
                          "backend (off by default: check-config otherwise runs nothing)")
    dev = sub.add_parser("devices", help="manage the device list")
    dsub = dev.add_subparsers(dest="devices_command", required=True)
    lst = dsub.add_parser("list", help="print the device list")
    add = dsub.add_parser("add", help="add a device")
    add.add_argument("name")
    add.add_argument("node_or_ip", help="VPN node ID, or the device's vpn IP")
    rm = dsub.add_parser("remove", help="remove a device")
    rm.add_argument("name")
    for sp in (lst, add, rm):   # WB1 (R45): --config also works after the devices subcommand
        sp.add_argument("--config", dest="config_sub", metavar="PATH", default=None)
    return p


def _err(msg):
    print(f"console-bridge: {msg}", file=sys.stderr)
    return 1


def _resolve_node(arg, config, whois):
    """Return a StableID for a StableID or vpn IP argument. Raises ValueError."""
    try:
        ip = ipaddress.ip_address(arg)
    except ValueError:
        ip = None
    if ip is None:
        if not is_valid_node_id(arg):
            raise ValueError("not a VPN node ID or IP address")
        return arg, None
    try:
        ident = whois.lookup(str(ip))
    except WhoisError as e:
        raise ValueError(f"whois of {ip} failed: {e}")
    if ident.tags:
        raise ValueError(f"{ip} is a tagged node ({', '.join(ident.tags)}); tagged nodes are refused")
    if ident.user != config.owner_login:
        raise ValueError(f"{ip} belongs to another vpn user, not owner_login")
    return ident.node, ident.name


def cmd_devices(args, config, whois, out):
    if args.devices_command == "list":
        devices = load_devices(config.devices_path, config.self_node)
        if not devices:
            print(f"(no devices in {config.devices_path})", file=out)
        for d in devices:
            print(f"{d.name}\t{d.node}", file=out)
        return 0
    if args.devices_command == "add":
        try:
            node, node_name = _resolve_node(args.node_or_ip, config, whois)
        except ValueError as e:
            return _err(str(e))
        if node == config.self_node:
            return _err("that is this server's own node; a server must never list itself")
        if node in config.peer_nodes:
            return _err("that is a peer server (peer_nodes); servers may call /health only")
        add_device(config.devices_path, args.name, node, config.self_node)
        extra = f" ({node_name})" if node_name else ""
        print(f"added {args.name!r} -> {node}{extra}", file=out)
        return 0
    if args.devices_command == "remove":
        remove_device(config.devices_path, args.name, config.self_node)
        print(f"removed {args.name!r}", file=out)
        return 0
    return _err("unknown devices command")


_PROBE_REASON_MAX = 120


def probe_whois(config, whois):
    """WB2: one whois lookup of this server's own listen_host. Returns (ok, line).

    On success the line names only the node name. A failure line carries a short, printable
    reason (it says "not JSON" when the answer wasn't JSON); never the answer, the login name
    or the node id."""
    try:
        ident = whois.lookup(config.listen_host)
    except WhoisError as e:
        reason = "".join(c if c.isprintable() else " " for c in str(e)).strip()
        for secret in (getattr(config, "owner_login", None), getattr(config, "self_node", None)):
            if isinstance(secret, str) and secret:
                reason = reason.replace(secret, "<redacted>")
        reason = reason[:_PROBE_REASON_MAX] or "unknown error"
        return False, f"whois probe: FAILED: {reason}"
    return True, f"whois probe: ok ({ident.name})"


def cmd_check_config(config, out, probe=False, whois=None):
    check_bind_address(config.listen_host)
    scheme = "https" if config.tls else "http"
    print(f"config ok: server_id={config.server_id}", file=out)
    print(f"would bind to {scheme}://{config.listen_host}:{config.listen_port}", file=out)
    print(f"peer nodes (GET /health only): {len(config.peer_nodes)}", file=out)
    print(f"audit dir: {config.audit_dir}", file=out)
    extra = f" ({config.launchd_agents_dir})" if config.jobs_source == "launchd" else ""
    print(f"jobs source: {config.jobs_source}{extra}", file=out)
    print(describe_whois(config), file=out)
    probe_ok = True
    if probe:   # only when asked; without --probe-whois check-config runs nothing
        probe_ok, line = probe_whois(config, whois or client_from_config(config))
        print(line, file=out)
    from .local_socket import describe_config as describe_local_socket
    print(describe_local_socket(config), file=out)
    try:
        devices = load_devices(config.devices_path, config.self_node)
        print(f"device list: {len(devices)} device(s) in {config.devices_path}", file=out)
    except DeviceListError as e:
        print(f"device list INVALID (every request would be refused): {e}", file=out)
        return 1
    if not config.tls:
        print("note: no tls_cert/tls_key set; serving plain HTTP inside WireGuard", file=out)
    return 0 if probe_ok else 1


def cmd_serve(config, out):
    """Assemble the whole bridge (app.py), listen on the vpn address, run until SIGTERM/SIGINT."""
    from .app import run_serve
    return run_serve(config, out)


def main(argv=None, whois=None, out=None):
    out = out or sys.stdout
    args = _parser().parse_args(argv)
    path = getattr(args, "config_sub", None) or args.config
    try:
        config = load_config(path)
        if args.command == "check-config":
            return cmd_check_config(config, out, probe=args.probe_whois, whois=whois)
        if args.command == "devices":
            return cmd_devices(args, config, whois or client_from_config(config), out)
        if args.command == "serve":
            return cmd_serve(config, out)
    except (ConfigError, DeviceListError) as e:
        return _err(str(e))
    except OSError as e:
        return _err(f"{e.strerror or e}")
    return _err("unknown command")
