"""VPN whois, by one of two backends (decision 14.33). Both fail closed.

* `localapi` (the default): GET /localapi/v0/whois?addr=<ip>:<port> over tailscaled's Unix
  socket, with Host `local-tailscaled.sock`. Used where tailscaled runs (Linux, the Linux server).
* `vpn_cli`: runs the VPN app's own command line tool,
  `[cli, "whois", "--json", "<ip>:<port>"]`, for the Mac's GUI app, which has no such socket.
  The argv is a fixed list (no shell); the only argument that varies is an address that
  `format_addr` has already parsed and re-printed. `whois` is the only subcommand ever run, and
  this module never opens any VPN file. The child gets no stdin, a minimal environment
  (exactly PATH=/usr/bin:/bin, HOME and TAILSCALE_BE_CLI=1; see `cli_env`), its own session,
  at most 1 MiB of stdout and the same timeout; on timeout its group is stopped through
  `proc_safety`.

Any error, timeout, bad status, non-zero exit, oversized or unparseable answer, or missing field
raises WhoisError. Both backends' answers are parsed by `parse_whois`, cached briefly (default
30 s, at most CACHE_MAX entries), keyed by peer IP.
"""
import dataclasses
import http.client
import ipaddress
import json
import os
import selectors
import socket
import subprocess
import threading
import time
import urllib.parse

from . import proc_safety

BACKEND_LOCALAPI = "localapi"
BACKEND_VPN_CLI = "vpn_cli"
BACKENDS = (BACKEND_LOCALAPI, BACKEND_VPN_CLI)
DEFAULT_BACKEND = BACKEND_LOCALAPI
DEFAULT_SOCKET = "/run/tailscale/tailscaled.sock"
DEFAULT_VPN_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
LOCALAPI_HOST = "local-tailscaled.sock"
MAX_RESPONSE = 1 << 20  # 1 MiB; a whois answer is a few KiB
CACHE_MAX = 512
CLI_ENV_PATH = "/usr/bin:/bin"
CLI_ENV_SWITCH = "TAILSCALE_BE_CLI"   # makes the GUI app binary act as its CLI (WB2, D1)
_STDERR_KEEP = 4096      # bytes of the CLI's stderr kept for the error message
_STDERR_SHOWN = 120      # characters of it shown in the message (the whole message is <= 200)
_STOP_GRACE = 0.2        # s between TERM and KILL when stopping a CLI child


class WhoisError(Exception):
    """whois failed or returned something unusable. The caller must refuse the request."""


@dataclasses.dataclass(frozen=True)
class Identity:
    user: str     # UserProfile.LoginName ("tagged-devices" for tagged nodes)
    node: str     # Node.StableID
    name: str     # Node.Name without the trailing dot
    tags: tuple   # Node.Tags (empty for a user's own device)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout):
        super().__init__(LOCALAPI_HOST, timeout=timeout)
        self._socket_path = socket_path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(self.timeout)
            s.connect(self._socket_path)
        except BaseException:
            s.close()
            raise
        self.sock = s


def parse_whois(data):
    """Turn a LocalAPI whois JSON object into an Identity. Raises WhoisError."""
    if not isinstance(data, dict):
        raise WhoisError("whois answer is not an object")
    node = data.get("Node")
    profile = data.get("UserProfile")
    if not isinstance(node, dict) or not isinstance(profile, dict):
        raise WhoisError("whois answer lacks Node or UserProfile")
    user = profile.get("LoginName")
    stable = node.get("StableID")
    name = node.get("Name")
    tags = node.get("Tags")  # omitted by tailscaled when the node has no tags
    for field, value in (("UserProfile.LoginName", user), ("Node.StableID", stable),
                         ("Node.Name", name)):
        if not isinstance(value, str) or not value:
            raise WhoisError(f"whois answer lacks {field}")
    if tags is None:
        tags = []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise WhoisError("whois Node.Tags is not a list of strings")
    return Identity(user=user, node=stable, name=name.rstrip("."), tags=tuple(tags))


def format_addr(ip, port=None):
    """`ip:port` (`[ip]:port` for IPv6), or just the IP when port is None."""
    addr = ipaddress.ip_address(ip)  # raises ValueError on junk
    if port is None:
        return str(addr)
    port = int(port)
    if not 0 <= port <= 65535:
        raise ValueError("port out of range")
    return f"[{addr}]:{port}" if addr.version == 6 else f"{addr}:{port}"


def cli_env():
    """The whole environment the VPN CLI child gets: exactly PATH, HOME and
    TAILSCALE_BE_CLI=1, and nothing from the parent environment.

    WB2 (D1): the Mac's GUI binary
    (/Applications/Tailscale.app/Contents/MacOS/Tailscale) acts as its command line tool only
    when it sees TAILSCALE_BE_CLI=1 (or TERM=dumb); started from the bridge with PATH and HOME
    alone it does not answer `whois --json`. TAILSCALE_BE_CLI=1 is the explicit switch, so it
    is used and TERM is not set."""
    return {"PATH": CLI_ENV_PATH, "HOME": os.path.expanduser("~"),
            CLI_ENV_SWITCH: "1"}


def cli_argv(cli_path, addr):
    """The exact argv for one CLI whois. `addr` must come from `format_addr`."""
    return [cli_path, "whois", "--json", addr]


def _excerpt(raw):
    text = raw.decode("utf-8", "replace")
    text = "".join(c if c.isprintable() else " " for c in text).strip()
    return text[:_STDERR_SHOWN]


def _check_backend(backend, socket_path, cli_path):
    if backend not in BACKENDS:
        raise ValueError(f"unknown whois backend {backend!r}")
    for value in (socket_path, cli_path):
        if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
            raise ValueError("whois socket and CLI paths must be absolute")


class WhoisClient:
    def __init__(self, socket_path=DEFAULT_SOCKET, timeout=2.0, cache_ttl=30.0,
                 clock=time.monotonic, backend=DEFAULT_BACKEND, cli_path=DEFAULT_VPN_CLI):
        _check_backend(backend, socket_path, cli_path)
        self.backend = backend
        self.socket_path = socket_path
        self.cli_path = cli_path
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._clock = clock
        self._cache = {}  # ip -> (expires_at, Identity)
        self._lock = threading.Lock()

    def lookup(self, ip, port=None):
        """Return the Identity of the vpn peer at ip (and port). Raises WhoisError."""
        try:
            key = str(ipaddress.ip_address(ip))
            addr = format_addr(ip, port)
        except (ValueError, TypeError) as e:
            raise WhoisError(f"bad peer address: {e}")
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        ident = self._query(addr)
        with self._lock:
            if len(self._cache) >= CACHE_MAX:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
                if len(self._cache) >= CACHE_MAX:
                    self._cache.clear()
            self._cache[key] = (self._clock() + self.cache_ttl, ident)
        return ident

    def clear_cache(self):
        with self._lock:
            self._cache.clear()

    def _query(self, addr):
        if self.backend == BACKEND_VPN_CLI:
            return self._query_cli(addr)
        return self._query_localapi(addr)

    def _query_cli(self, addr):
        """Run `[cli, "whois", "--json", addr]` and parse its stdout. Raises WhoisError."""
        deadline = time.monotonic() + self.timeout
        try:
            proc = subprocess.Popen(cli_argv(self.cli_path, addr), shell=False,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=cli_env(), close_fds=True,
                                    start_new_session=True)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise WhoisError(f"vpn whois could not start: {type(e).__name__}")
        out, err = bytearray(), bytearray()
        sel = selectors.DefaultSelector()
        try:
            sel.register(proc.stdout, selectors.EVENT_READ, "out")
            sel.register(proc.stderr, selectors.EVENT_READ, "err")
            while sel.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise WhoisError("vpn whois timed out")
                for key, _ in sel.select(left):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    elif key.data == "out":
                        out += chunk
                        if len(out) > MAX_RESPONSE:
                            raise WhoisError("vpn whois answer too large")
                    elif len(err) < _STDERR_KEEP:
                        err += chunk[:_STDERR_KEEP - len(err)]
            # Both pipes closed: wait (without reaping) for the leader to exit.
            if not proc_safety.wait_exit_unreaped(proc, max(0.0, deadline - time.monotonic())):
                raise WhoisError("vpn whois timed out")
            # Clean up anything left in its group, then reap it.
            proc_safety.stop_child(proc, grace=_STOP_GRACE)
            rc = proc.returncode
            if rc != 0:
                raise WhoisError(f"vpn whois exited {rc}: {_excerpt(err)}"[:200])
            try:
                data = json.loads(bytes(out))
            except ValueError as e:
                raise WhoisError(f"vpn whois answer is not JSON: {type(e).__name__}")
        except WhoisError:
            raise
        except (OSError, ValueError) as e:
            raise WhoisError(f"vpn whois failed: {type(e).__name__}: {e}"[:200])
        finally:
            if proc.returncode is None:
                proc_safety.stop_child(proc, grace=_STOP_GRACE)
            sel.close()
            for f in (proc.stdout, proc.stderr):
                try:
                    f.close()
                except OSError:
                    pass
        return parse_whois(data)

    def _query_localapi(self, addr):
        deadline = time.monotonic() + self.timeout
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            path = "/localapi/v0/whois?addr=" + urllib.parse.quote(addr, safe="")
            conn.request("GET", path, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read(MAX_RESPONSE + 1)
            if time.monotonic() > deadline:
                raise WhoisError("whois timed out")
            if resp.status != 200:
                raise WhoisError(f"whois HTTP {resp.status}")
            if len(body) > MAX_RESPONSE:
                raise WhoisError("whois answer too large")
            try:
                data = json.loads(body)
            except ValueError as e:
                raise WhoisError(f"whois answer is not JSON: {type(e).__name__}")
        except WhoisError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise WhoisError(f"whois failed: {type(e).__name__}: {e}"[:200])
        finally:
            conn.close()
        return parse_whois(data)


def client_from_config(config, **kwargs):
    """The WhoisClient a server or the CLI uses, built from config's whois keys.

    `whois_backend`, `whois_socket` and `vpn_cli` (validated in config.py); a config
    object without them (an older test double) gets the defaults: localapi on the Linux socket.
    """
    return WhoisClient(socket_path=getattr(config, "whois_socket", DEFAULT_SOCKET),
                       backend=getattr(config, "whois_backend", DEFAULT_BACKEND),
                       cli_path=getattr(config, "vpn_cli", DEFAULT_VPN_CLI),
                       **kwargs)


def describe(config):
    """One line for check-config: which backend, and its path."""
    backend = getattr(config, "whois_backend", DEFAULT_BACKEND)
    if backend == BACKEND_VPN_CLI:
        return f"whois backend: {backend} ({getattr(config, 'vpn_cli', DEFAULT_VPN_CLI)})"
    return f"whois backend: {backend} (socket {getattr(config, 'whois_socket', DEFAULT_SOCKET)})"
