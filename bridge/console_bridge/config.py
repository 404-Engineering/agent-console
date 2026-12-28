"""Bridge configuration: ~/.config/agent-console/bridge.json (JSON, strictly validated).

The config never enables loopback binding: that is only possible from code, through the
`allow_loopback_for_tests` flag, which the tests use. See `check_bind_address`.
"""
import dataclasses
import ipaddress
import json
import os
import re

from . import whois

DEFAULT_CONFIG_PATH = "~/.config/agent-console/bridge.json"
DEFAULT_DEVICES_PATH = "~/.config/agent-console/devices.json"
DEFAULT_AUDIT_DIR = "~/.local/state/agent-console/audit"
DEFAULT_STATE_DIR = "~/.local/state/agent-console"
DEFAULT_AGENTS_ROOT = "~/agents"
DEFAULT_DEPARTMENTS_PATH = "~/.config/agent-console/departments.json"
DEFAULT_NOTIFY_PATH = "~/.config/agent-console/notify.json"
DEFAULT_HERDR_SOCKET = "~/.config/herdr/herdr.sock"
DEFAULT_HERDR_BIN = "~/.local/bin/herdr"
DEFAULT_TRANSCRIPTS_ROOT = "~/.claude/projects"
JOBS_SOURCES = ("systemd", "launchd")
DEFAULT_LAUNCHD_AGENTS_DIR = "~/Library/LaunchAgents"

# the VPN's address ranges: CGNAT IPv4 and the VPN's ULA IPv6 prefix.
VPN_V4 = ipaddress.ip_network("100.64.0.0/10")
VPN_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_SERVER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9]{4,64}$")

REQUIRED_KEYS = ("server_id", "listen_host", "listen_port", "owner_login", "self_node")
OPTIONAL_KEYS = ("peer_nodes", "tls_cert", "tls_key", "devices_path", "audit_dir",
                 "state_dir", "agents_root", "departments_path", "notify_path", "herdr_socket",
                 "herdr_bin", "transcripts_root", "repos", "read_only", "peer_health_urls",
                 "mac_sleep_is_normal", "search_retention_days", "host_names",
                 "whois_backend", "whois_socket", "vpn_cli", "local_socket",
                 "jobs_source", "launchd_agents_dir", "launchd_label_prefixes")
# LS1 (decision 14.32). macOS's sun_path is 104 bytes including the NUL; Linux's is 108.
LOCAL_SOCKET_MAX_PATH_BYTES = 103
LOCAL_SOCKET_KEYS = ("enabled", "path")
DEFAULT_SEARCH_RETENTION_DAYS = 90
MAX_HOST_NAMES = 16
# A DNS name as it may appear in a Host header: letters, digits and '-' labels, dot-separated.
_HOST_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ConfigError(ValueError):
    """The config file is missing, unreadable or invalid. The message says what to fix."""


@dataclasses.dataclass(frozen=True)
class Config:
    server_id: str
    listen_host: str
    listen_port: int
    owner_login: str
    self_node: str
    peer_nodes: tuple = ()
    tls_cert: str | None = None
    tls_key: str | None = None
    devices_path: str = os.path.expanduser(DEFAULT_DEVICES_PATH)
    audit_dir: str = os.path.expanduser(DEFAULT_AUDIT_DIR)
    # Used by the app assembly (app.py); all optional, all plain paths.
    state_dir: str = os.path.expanduser(DEFAULT_STATE_DIR)
    agents_root: str = os.path.expanduser(DEFAULT_AGENTS_ROOT)
    departments_path: str = os.path.expanduser(DEFAULT_DEPARTMENTS_PATH)
    notify_path: str = os.path.expanduser(DEFAULT_NOTIFY_PATH)
    herdr_socket: str = os.path.expanduser(DEFAULT_HERDR_SOCKET)
    herdr_bin: str = os.path.expanduser(DEFAULT_HERDR_BIN)
    transcripts_root: str = os.path.expanduser(DEFAULT_TRANSCRIPTS_ROOT)
    repos: tuple = ()
    # AP2. read_only: no write route is registered (input, approve, confirm, pending, lifecycle,
    # waiting answer, alert ack). Default True: the bridge is read-only unless the file says
    # `"read_only": false`.
    read_only: bool = True
    peer_health_urls: tuple = ()        # ((peer server id, URL), ...): vpn or loopback only
    mac_sleep_is_normal: bool = False
    search_retention_days: int = DEFAULT_SEARCH_RETENTION_DAYS
    # FX1 (SR1 F1). Extra names a client may put in the Host header besides listen_host, e.g.
    # the MagicDNS name "server1.<vpn>.ts.net". Lowercase, no trailing dot, no port.
    host_names: tuple = ()
    # WB1 (decision 14.33). How whois is asked: "localapi" (tailscaled's socket, the default) or
    # "vpn_cli" (the Mac's VPN app tool). Both paths absolute; existence not checked.
    whois_backend: str = whois.DEFAULT_BACKEND
    whois_socket: str = whois.DEFAULT_SOCKET
    vpn_cli: str = whois.DEFAULT_VPN_CLI
    # LS1 (decision 14.32). A second, local-only listener on a Unix socket for the Mac app.
    # Off unless bridge.json has `"local_socket": {"enabled": true, "path": "/abs/path"}`.
    local_socket_enabled: bool = False
    local_socket_path: str | None = None
    # LJ1 (R3). Where `GET /v1/jobs` reads jobs from: "systemd" (default) or "launchd" (read-only
    # `launchctl print`, for the Mac). launchd_agents_dir holds the plists.
    jobs_source: str = "systemd"
    launchd_agents_dir: str = os.path.expanduser(DEFAULT_LAUNCHD_AGENTS_DIR)
    # LJ2 (D3). Only launchd labels starting with one of these are listed (plus any label a
    # department's jobs names). Empty: only department labels if any exist, else everything.
    launchd_label_prefixes: tuple = ()

    @property
    def tls(self):
        return bool(self.tls_cert and self.tls_key)


def is_valid_node_id(value):
    """A VPN node ID looks like `nXXXXXXXXCNTRL`: plain letters and digits."""
    return isinstance(value, str) and bool(_NODE_ID_RE.match(value))


def check_bind_address(host, allow_loopback_for_tests=False):
    """Return the parsed address if the bridge may bind to it; raise ConfigError otherwise.

    Allowed: one IPv4 address in 100.64.0.0/10 or one IPv6 address in fd7a:115c:a1e0::/48.
    Loopback only when `allow_loopback_for_tests` is passed in code (never from config/CLI).
    Refused: host names, 0.0.0.0, ::, LAN, public and every other address.
    """
    if not isinstance(host, str) or not host:
        raise ConfigError("listen_host must be a vpn IP address string")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise ConfigError(f"listen_host {host!r} is not an IP address (names are not allowed)")
    if ip.is_unspecified:
        raise ConfigError(f"refusing to listen on {host}: the all-addresses bind is never allowed")
    if ip.is_loopback:
        if allow_loopback_for_tests:
            return ip
        raise ConfigError(f"refusing to listen on {host}: loopback is for tests only")
    if (ip.version == 4 and ip in VPN_V4) or (ip.version == 6 and ip in VPN_V6):
        if ip.version == 4 and ip in (VPN_V4.network_address, VPN_V4.broadcast_address):
            raise ConfigError(f"refusing to listen on {host}: not a host address")
        return ip
    raise ConfigError(f"refusing to listen on {host}: not a vpn address "
                      f"({VPN_V4} or {VPN_V6})")


def parse_host_name(value):
    """Validate one `host_names` entry and return it normalised (lowercase, no trailing dot).

    Accepted: a DNS name (labels of letters, digits and '-', at most 253 characters) or a
    vpn IP address. Refused: ports, wildcards, 'localhost', other IP addresses, spaces.
    """
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ConfigError("host_names entries must be host names such as 'server1.example.ts.net'")
    name = value.strip().lower()
    if name != value.lower():
        raise ConfigError(f"host_names entry {value!r} has spaces")
    if name.endswith("."):
        name = name[:-1]
    try:
        ip = ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        check_bind_address(str(ip))     # vpn addresses only
        return ip.compressed
    labels = name.split(".")
    if not name or not all(_HOST_LABEL_RE.match(x) for x in labels):
        raise ConfigError(f"host_names entry {value!r} is not a plain host name "
                          "(letters, digits, '-' and dots; no port, no wildcard)")
    if labels[-1].isdigit():
        raise ConfigError(f"host_names entry {value!r} is not a host name")
    if name == "localhost" or name.endswith(".localhost"):
        raise ConfigError("host_names must not contain localhost")
    return name


def _path(value, key):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} must be a non-empty path string")
    return os.path.abspath(os.path.expanduser(value))


def _abs_path(value, key):
    """An absolute path string, checked for form only (the file need not exist here)."""
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        raise ConfigError(f"{key} must be an absolute path (starting with '/')")
    return os.path.normpath(value)


def parse_local_socket_path(value):
    """Validate the local socket path: `~` expanded, absolute, no NUL, no '..' parts, at most
    103 bytes as UTF-8 (macOS's sun_path limit). Returns the normalised path."""
    key = "local_socket.path"
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ConfigError(f"{key} must be an absolute path string with no NUL")
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise ConfigError(f"{key} must be absolute (starting with '/' or '~/')")
    if ".." in path.split("/"):
        raise ConfigError(f"{key} must not contain '..'")
    path = os.path.normpath(path)
    try:
        n = len(path.encode("utf-8"))
    except UnicodeEncodeError:
        raise ConfigError(f"{key} is not valid UTF-8")
    if n > LOCAL_SOCKET_MAX_PATH_BYTES:
        raise ConfigError(f"{key} is {n} bytes; a Unix socket path may be at most "
                          f"{LOCAL_SOCKET_MAX_PATH_BYTES} bytes (macOS limit)")
    if path == "/" or path.endswith("/"):
        raise ConfigError(f"{key} must name a file, not a directory")
    return path


def parse_local_socket(value):
    """`"local_socket": {"enabled": bool, "path": str}`. Returns (enabled, path or None)."""
    if value is None:
        return False, None
    if not isinstance(value, dict):
        raise ConfigError('local_socket must be an object: {"enabled": false, "path": "/abs/path"}')
    unknown = sorted(set(value) - set(LOCAL_SOCKET_KEYS))
    if unknown:
        raise ConfigError(f"unknown local_socket keys: {', '.join(unknown)}")
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("local_socket.enabled must be true or false")
    path = value.get("path")
    if path is None:
        if enabled:
            raise ConfigError("local_socket.path is required when local_socket.enabled is true")
        return False, None
    return enabled, parse_local_socket_path(path)


def parse_config(data):
    """Validate a decoded JSON object and return a Config. Raises ConfigError."""
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(data) - set(REQUIRED_KEYS) - set(OPTIONAL_KEYS))
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(unknown)}")
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise ConfigError(f"missing config keys: {', '.join(missing)}")

    server_id = data["server_id"]
    if not isinstance(server_id, str) or not _SERVER_ID_RE.match(server_id):
        raise ConfigError("server_id must be 1-32 lowercase letters, digits or '-' (e.g. 'linux')")

    listen_host = data["listen_host"]
    check_bind_address(listen_host)  # never loopback from a config file

    port = data["listen_port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError("listen_port must be an integer from 1 to 65535")

    owner = data["owner_login"]
    if not isinstance(owner, str) or not owner or owner != owner.strip() or any(c.isspace() for c in owner):
        raise ConfigError("owner_login must be the owner's vpn login (no spaces)")
    if owner == "tagged-devices":
        raise ConfigError("owner_login cannot be 'tagged-devices'")

    self_node = data["self_node"]
    if not is_valid_node_id(self_node):
        raise ConfigError("self_node must be this server's VPN node ID (letters and digits)")

    peers = data.get("peer_nodes", [])
    if not isinstance(peers, list) or not all(is_valid_node_id(p) for p in peers):
        raise ConfigError("peer_nodes must be a list of VPN node IDs")
    if self_node in peers:
        raise ConfigError("peer_nodes must not contain self_node")
    if len(set(peers)) != len(peers):
        raise ConfigError("peer_nodes has duplicates")

    tls_cert = data.get("tls_cert")
    tls_key = data.get("tls_key")
    if (tls_cert is None) != (tls_key is None):
        raise ConfigError("tls_cert and tls_key must be set together, or both left out")
    if tls_cert is not None:
        tls_cert = _path(tls_cert, "tls_cert")
        tls_key = _path(tls_key, "tls_key")

    devices_path = _path(data.get("devices_path", DEFAULT_DEVICES_PATH), "devices_path")
    audit_dir = _path(data.get("audit_dir", DEFAULT_AUDIT_DIR), "audit_dir")

    extra = {}
    for key, default in (("state_dir", DEFAULT_STATE_DIR), ("agents_root", DEFAULT_AGENTS_ROOT),
                         ("departments_path", DEFAULT_DEPARTMENTS_PATH),
                         ("notify_path", DEFAULT_NOTIFY_PATH), ("herdr_socket", DEFAULT_HERDR_SOCKET),
                         ("herdr_bin", DEFAULT_HERDR_BIN),
                         ("transcripts_root", DEFAULT_TRANSCRIPTS_ROOT)):
        extra[key] = _path(data.get(key, default), key)
    repos = data.get("repos", [])
    if not isinstance(repos, list):
        raise ConfigError("repos must be a list of repository paths")
    extra["repos"] = tuple(_path(r, "repos") for r in repos)

    read_only = data.get("read_only", True)
    if not isinstance(read_only, bool):
        raise ConfigError("read_only must be true or false")
    extra["read_only"] = read_only
    from .peers import PeerConfigError, parse_peer_config
    try:
        peer_cfg = parse_peer_config({k: data[k] for k in ("peer_health_urls", "mac_sleep_is_normal")
                                      if k in data})
    except PeerConfigError as e:
        raise ConfigError(str(e))
    for peer in peer_cfg.health_urls:
        if not _SERVER_ID_RE.match(peer) or peer == server_id:
            raise ConfigError("peer_health_urls keys must be other servers' ids (e.g. 'mac')")
    extra["peer_health_urls"] = tuple(sorted(peer_cfg.health_urls.items()))
    extra["mac_sleep_is_normal"] = peer_cfg.mac_sleep_is_normal
    days = data.get("search_retention_days", DEFAULT_SEARCH_RETENTION_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
        raise ConfigError("search_retention_days must be an integer from 1 to 3650")
    extra["search_retention_days"] = days
    names = data.get("host_names", [])
    if not isinstance(names, list) or len(names) > MAX_HOST_NAMES:
        raise ConfigError(f"host_names must be a list of up to {MAX_HOST_NAMES} host names")
    parsed = []
    for n in names:
        p = parse_host_name(n)
        if p not in parsed:
            parsed.append(p)
    extra["host_names"] = tuple(parsed)

    backend = data.get("whois_backend", whois.DEFAULT_BACKEND)
    if not isinstance(backend, str) or backend not in whois.BACKENDS:
        raise ConfigError(f"whois_backend must be one of: {', '.join(whois.BACKENDS)}")
    extra["whois_backend"] = backend
    extra["whois_socket"] = _abs_path(data.get("whois_socket", whois.DEFAULT_SOCKET), "whois_socket")
    extra["vpn_cli"] = _abs_path(data.get("vpn_cli", whois.DEFAULT_VPN_CLI),
                                       "vpn_cli")
    extra["local_socket_enabled"], extra["local_socket_path"] = parse_local_socket(
        data.get("local_socket"))
    source = data.get("jobs_source", "systemd")
    if not isinstance(source, str) or source not in JOBS_SOURCES:
        raise ConfigError(f"jobs_source must be one of: {', '.join(JOBS_SOURCES)}")
    extra["jobs_source"] = source
    agents_dir = data.get("launchd_agents_dir", DEFAULT_LAUNCHD_AGENTS_DIR)
    if not isinstance(agents_dir, str) or not agents_dir or "\x00" in agents_dir:
        raise ConfigError("launchd_agents_dir must be an absolute path string")
    extra["launchd_agents_dir"] = _abs_path(os.path.expanduser(agents_dir), "launchd_agents_dir")
    prefixes = data.get("launchd_label_prefixes", [])
    if (not isinstance(prefixes, list) or len(prefixes) > 64
            or not all(isinstance(p, str) and p and len(p) <= 128 and p.isascii() and p.isprintable()
                       and " " not in p for p in prefixes)):
        raise ConfigError("launchd_label_prefixes must be a list of up to 64 non-empty label prefixes")
    extra["launchd_label_prefixes"] = tuple(dict.fromkeys(prefixes))

    return Config(server_id=server_id, listen_host=listen_host, listen_port=port,
                  owner_login=owner, self_node=self_node, peer_nodes=tuple(peers),
                  tls_cert=tls_cert, tls_key=tls_key, devices_path=devices_path,
                  audit_dir=audit_dir, **extra)


def load_config(path=None):
    """Read and validate the config file. Raises ConfigError with a clear message."""
    path = os.path.expanduser(path or DEFAULT_CONFIG_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"config file {path} is not valid JSON: {e}")
    except OSError as e:
        raise ConfigError(f"cannot read config file {path}: {e.strerror or e}")
    try:
        return parse_config(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}")
