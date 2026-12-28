"""The bridge HTTP(S) server: vpn-only bind, whois gate, audit line, small JSON router.

Every request passes `BridgeApp.authorize(handler)` once, before routing. That method is the
single gate; the WebSocket upgrade (B3) must call it too, before switching protocols.

Handlers: `handler(ctx: RequestContext) -> (status, dict)`. Handlers with side effects
(C1 control) must write their own audit line with `app.audit.append(...)` BEFORE acting;
the per-request line written here comes after the handler has run.
"""
import dataclasses
import errno
import functools
import io
import ipaddress
import json
import os
import pwd
import socket
import ssl
import sys
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import auth
from . import websocket
from .audit import AuditError, AuditLog
from .config import VPN_V4, VPN_V6, ConfigError, check_bind_address
from .devices import DeviceList
from .whois import WhoisError, client_from_config

VERSION = "0.1.0"
MAX_BODY = 64 * 1024        # bytes
MAX_PATH = 2048             # characters in the request target
SOCKET_TIMEOUT = 10         # seconds per socket operation (read, write, TLS handshake)

# FX1 (SR1 F3, F4): the front door must be cheap for anyone it refuses.
HEAD_TIMEOUT = 10.0         # seconds for the TLS handshake + request line + all headers
BODY_TIMEOUT = 10.0         # seconds for the whole body (authorized callers only)
MAX_CONNECTIONS = 64        # open connections in total (WebSockets included)
MAX_CONNECTIONS_PER_IP = 16 # open connections from one peer address
AUDIT_FIELD_MAX = 200       # characters kept of any request-supplied audit field
REFUSALS_PER_MIN = 60       # refused-request audit lines per peer address per minute
REFUSAL_WINDOW = 60.0       # seconds
REFUSAL_MAX_PEERS = 1024    # peer addresses tracked by the refusal limiter

FORBIDDEN = {"error": "forbidden"}
STREAM_PATH = "/v1/stream"  # WebSocket upgrade (B3); active only when app.stream is set
# Headers only browsers send. A /v1 request (or the WebSocket upgrade) carrying any of them is
# refused, reads included: a page on a listed device must not read the API (SR1 F1).
BROWSER_HEADERS = ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest",
                   "Sec-Fetch-User")


def _cap(value, limit=AUDIT_FIELD_MAX):
    """Shorten a request-supplied string for the audit log."""
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "..."


def retry_after_seconds(body):
    """Whole seconds for a Retry-After header from the body's `retry_after` (rounded up, 1 to
    3600), or None when the body has no usable `retry_after` (then no header is sent)."""
    v = body.get("retry_after") if isinstance(body, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    v = min(max(v, 1), 3600)
    return int(-(-v // 1))


def normalise_host_name(host):
    """Lowercase, no trailing dot; IP literals in compressed form (no brackets)."""
    host = host.lower()
    if host.endswith("."):
        host = host[:-1]
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return host


def parse_host_header(value):
    """Split a Host header into (name, port or None). Returns None when it is malformed."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 260 or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in value):
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        name, rest = value[1:end], value[end + 1:]
        try:
            if ipaddress.ip_address(name).version != 6:
                return None
        except ValueError:
            return None
        if rest == "":
            return normalise_host_name(name), None
        if not rest.startswith(":"):
            return None
        port_s = rest[1:]
    else:
        if value.count(":") > 1:
            return None              # a bare IPv6 address must be bracketed
        name, _, port_s = value.partition(":")
        if ":" not in value:
            port_s = None
        if not name or "@" in name or "/" in name:
            return None
    if port_s is None:
        return normalise_host_name(name), None
    if not port_s.isdigit() or len(port_s) > 5 or not 0 < int(port_s) <= 65535:
        return None
    return normalise_host_name(name), int(port_s)


def host_allowed(value, names, ports):
    """True when a Host header names this server: one of `names`, port absent or in `ports`."""
    parsed = parse_host_header(value)
    if parsed is None:
        return False
    name, port = parsed
    return name in names and (port is None or port in ports)


def browser_header(headers):
    """The first browser-only header present on a request, or None."""
    for h in BROWSER_HEADERS:
        if headers.get(h) is not None:
            return h
    return None


class RefusalLimiter:
    """Caps refused-request audit lines per peer address (SR1 F3).

    `admit(ip)` says whether the next refused line may be written: the first `per_window`
    in each window, after that they are only counted. `note_connection(ip)` counts a
    connection closed at accept time (never written one by one). `due()` returns one summary
    record per address whose window has ended with something counted; it is called from the
    server's poll loop and on each refusal, so a summary appears within about a minute.
    """

    def __init__(self, per_window=REFUSALS_PER_MIN, window=REFUSAL_WINDOW,
                 max_peers=REFUSAL_MAX_PEERS, clock=time.monotonic):
        self.per_window = per_window
        self.window = window
        self.max_peers = max_peers
        self.clock = clock
        self._lock = threading.Lock()
        self._peers = {}      # ip -> [window start, written, suppressed, connections refused]

    def _slot(self, ip, now):
        slot = self._peers.get(ip)
        if slot is None:
            if len(self._peers) >= self.max_peers:
                ip = "*"           # too many addresses: one shared bucket
                slot = self._peers.get(ip)
            if slot is None:
                slot = self._peers[ip] = [now, 0, 0, 0]
        return slot

    def admit(self, ip):
        now = self.clock()
        with self._lock:
            slot = self._peers.get(ip)
            if slot is not None and now - slot[0] >= self.window and not (slot[2] or slot[3]):
                del self._peers[ip]          # old window with nothing to report: start afresh
                slot = None
            if slot is None:
                slot = self._slot(ip, now)
            if now - slot[0] < self.window and slot[1] < self.per_window:
                slot[1] += 1
                return True
            slot[2] += 1      # over the cap (or an ended window whose summary is not out yet)
            return False

    def note_connection(self, ip):
        now = self.clock()
        with self._lock:
            slot = self._peers.get(ip)
            if slot is not None and now - slot[0] >= self.window and not (slot[2] or slot[3]):
                del self._peers[ip]
            self._slot(ip, now)[3] += 1

    def due(self):
        """Summary records for ended windows (and forget them)."""
        now = self.clock()
        out = []
        with self._lock:
            for ip in list(self._peers):
                start, _written, suppressed, conns = self._peers[ip]
                if now - start < self.window:
                    continue
                del self._peers[ip]
                if suppressed or conns:
                    out.append({"event": "refused.summary", "peer": ip, "status": 403,
                                "suppressed": suppressed, "connections_refused": conns,
                                "window_s": int(self.window),
                                "reason": "refusals over %d a minute are counted, not logged"
                                          % self.per_window})
        return out


class BindError(Exception):
    """The server could not bind; the message says why."""


# ---- LS1 (decision 14.32): the local Unix-socket listener's caller --------------------------
LOCAL_PEER = "local"          # `peer` in audit records, and the refusal limiter's key
LOCAL_DEVICE = "local"        # device_name of the local caller


class LocalAddress(tuple):
    """`client_address` of a connection on the local Unix socket (local_socket.py).

    Looks like ("local", 0) to every reader of `client_address[0]` / `[1]` (audit `peer`,
    the refusal limiter, the stream's audit lines), and carries the peer's uid as read with
    SO_PEERCRED / LOCAL_PEERCRED when the connection was accepted (`uid`, or None with
    `error` set when that failed). `BridgeApp.authorize` sends these to `authorize_local`;
    a TCP connection's address is a plain tuple and never takes that path.
    """

    def __new__(cls, uid, error=None):
        self = super().__new__(cls, (LOCAL_PEER, 0))
        self.uid = uid
        self.error = error
        return self


@functools.lru_cache(maxsize=8)
def _login_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError, TypeError):
        return f"uid:{uid}"


def local_identity(uid):
    """An identity-shaped record for audit lines of the local listener (no vpn whois)."""
    ok = type(uid) is int
    return types.SimpleNamespace(user=_login_name(uid) if ok else None,
                                 node=f"local:uid:{uid}" if ok else None,
                                 name=LOCAL_DEVICE, tags=())


@dataclasses.dataclass(frozen=True)
class Caller:
    """Who is calling, as decided by authorize()."""
    role: str                 # auth.ROLE_DEVICE or auth.ROLE_PEER
    device_name: str | None   # name from the device list (None for a peer server)
    node: str                 # VPN node ID
    node_name: str
    user: str


@dataclasses.dataclass
class AuthOutcome:
    caller: Caller | None     # None when refused
    reason: str | None        # refusal reason (audit only)
    identity: object = None   # whois.Identity or None

    @property
    def allowed(self):
        return self.caller is not None


@dataclasses.dataclass
class RequestContext:
    method: str
    path: str
    query: dict               # name -> list of values
    body: object              # parsed JSON, or None when there was no body
    caller: Caller
    peer_ip: str
    headers: object           # http.client.HTTPMessage
    app: "BridgeApp"
    params: dict = dataclasses.field(default_factory=dict)   # <name> segments of the route, decoded


class Router:
    """Exact paths, plus templates with `<name>` segments (e.g. `/v1/journal/<date>`).

    A template segment matches exactly one non-empty path segment; its value is percent-decoded
    and given to the handler as `ctx.params[name]`. Exact paths win over templates.
    """

    def __init__(self):
        self._routes = {}     # path -> {method: handler}
        self._templates = []  # (segments, {method: handler})

    @staticmethod
    def _segments(path):
        return path.split("/")

    def add(self, method, path, handler):
        method = method.upper()
        if not path.startswith("/"):
            raise ValueError("route paths start with '/'")
        if "<" in path:
            segs = self._segments(path)
            for seg in segs:
                if ("<" in seg or ">" in seg) and not (seg.startswith("<") and seg.endswith(">")
                                                       and len(seg) > 2):
                    raise ValueError("a <name> must be a whole path segment")
            shape = [("<>" if x.startswith("<") else x) for x in segs]
            for tsegs, methods in self._templates:
                if [("<>" if x.startswith("<") else x) for x in tsegs] == shape:
                    break
            else:
                methods = {}
                self._templates.append((segs, methods))
        else:
            methods = self._routes.setdefault(path, {})
        if method in methods:
            raise ValueError(f"route already defined: {method} {path}")
        methods[method] = handler

    def resolve(self, method, path):
        """Return (handler, params, None), or (None, {}, 404) / (None, {}, 405)."""
        methods = self._routes.get(path)
        params = {}
        if methods is None:
            segs = self._segments(path)
            for tsegs, tmethods in self._templates:
                if len(tsegs) != len(segs):
                    continue
                found = {}
                for t, v in zip(tsegs, segs):
                    if t.startswith("<"):
                        if not v:
                            break
                        found[t[1:-1]] = urllib.parse.unquote(v)
                    elif t != v:
                        break
                else:
                    methods, params = tmethods, found
                    break
        if methods is None:
            return None, {}, 404
        handler = methods.get(method)
        if handler is None:
            return None, {}, 405
        return handler, params, None

    def match(self, method, path):
        """Return (handler, None), or (None, 404) / (None, 405)."""
        handler, _params, miss = self.resolve(method, path)
        return handler, miss


def _health(ctx):
    return 200, {"ok": True, "server_id": ctx.app.config.server_id, "version": VERSION}


def _whoami(ctx):
    return 200, {"device": ctx.caller.device_name, "node": ctx.caller.node,
                 "role": ctx.caller.role, "server_id": ctx.app.config.server_id}


class BridgeApp:
    """Config, device list, whois client, audit log and routes for one server."""

    def __init__(self, config, whois=None, devices=None, audit=None):
        self.config = config
        self.whois = whois or client_from_config(config)   # WB1: localapi or vpn_cli
        self.devices = devices or DeviceList(config.devices_path, config.self_node)
        self.audit = audit or AuditLog(config.audit_dir)
        self.router = Router()
        self.stream = None    # streaming.StreamHub, set by streaming.install(); None: no upgrade
        self.refusals = RefusalLimiter()
        self.router.add("GET", auth.HEALTH_PATH, _health)
        self.router.add("GET", "/v1/whoami", _whoami)

    def audit_refusal(self, rec):
        """Write a refused request's line, unless its peer is over the per-minute cap.

        Returns True when written (or counted). Never raises; refusals stay refusals.
        """
        self.flush_refusal_summaries()
        if not self.refusals.admit(rec.get("peer")):
            return True
        try:
            self.audit.append(rec)
        except Exception as e:
            sys.stderr.write(f"console-bridge: audit write failed: {e}\n")
            return False
        return True

    def flush_refusal_summaries(self):
        for rec in self.refusals.due():
            rec["server_id"] = self.config.server_id
            try:
                self.audit.append(rec)
            except Exception as e:
                sys.stderr.write(f"console-bridge: audit write failed: {e}\n")

    def authorize(self, handler, path=None):
        """THE gate. Decide whether the peer on `handler`'s connection may make this request.

        Returns an AuthOutcome; `outcome.caller` is the identity, or None when refused.
        Fails closed on any whois or device-list error. Also used by the WebSocket upgrade.
        A connection on the local Unix socket (LS1) is decided by `authorize_local` instead.
        """
        addr = handler.client_address
        if isinstance(addr, LocalAddress):
            return self.authorize_local(addr)
        if not isinstance(addr, tuple) or len(addr) < 2:
            return AuthOutcome(None, "no peer address")
        peer_ip, peer_port = addr[0], addr[1]
        if path is None:
            path = urllib.parse.urlsplit(handler.path).path
        try:
            identity = self.whois.lookup(peer_ip, peer_port)
        except WhoisError as e:
            return AuthOutcome(None, f"whois failed: {e}"[:200])
        except Exception as e:  # anything unexpected: fail closed
            return AuthOutcome(None, f"whois error: {type(e).__name__}"[:200])
        try:
            by_node, dev_err = self.devices.current()
        except Exception as e:
            by_node, dev_err = {}, f"{type(e).__name__}"
        d = auth.decide(identity, self.config, by_node, handler.command, path,
                        devices_error=dev_err)
        if not d.allowed:
            return AuthOutcome(None, d.reason, identity)
        caller = Caller(role=d.role, device_name=d.device_name, node=identity.node,
                        node_name=identity.name, user=identity.user)
        return AuthOutcome(caller, None, identity)

    def authorize_local(self, addr):
        """The local Unix socket's gate (LS1, decision 14.32). No vpn whois.

        Only the uid running the bridge is accepted. The peer's uid was read from the kernel
        when the connection was accepted; a failed read (`addr.uid` None) is a refusal.
        The caller is one fixed device ("local"), so the same-node confirm rule and the
        per-device rate limits treat every local client as one device.
        """
        uid = getattr(addr, "uid", None)
        if type(uid) is not int:
            err = getattr(addr, "error", None) or "no peer uid"
            return AuthOutcome(None, f"local: peer credentials unavailable: {err}"[:200],
                               local_identity(None))
        if uid != os.getuid():
            return AuthOutcome(None, f"local: wrong uid {uid}", local_identity(uid))
        ident = local_identity(uid)
        caller = Caller(role=auth.ROLE_DEVICE, device_name=LOCAL_DEVICE, node=ident.node,
                        node_name=LOCAL_DEVICE, user=ident.user)
        return AuthOutcome(caller, None, ident)


class _DeadlineReader(io.RawIOBase):
    """Socket reader that enforces the handler's overall deadline while one is set.

    The per-operation socket timeout alone lets a client keep a thread forever by sending one
    byte every few seconds (SR1 F4). While `handler.read_deadline` is set, each read gets only
    the time left, and a read after the deadline fails with TimeoutError.
    """

    def __init__(self, sock, handler):
        super().__init__()
        self._sock = sock
        self._handler = handler

    def readable(self):
        return True

    def readinto(self, b):
        deadline = self._handler.read_deadline
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("request deadline passed")
            self._sock.settimeout(min(left, self._handler.timeout))
        return self._sock.recv_into(b)


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "console-bridge"
    sys_version = ""
    timeout = SOCKET_TIMEOUT
    protocol_version = "HTTP/1.0"   # one request per connection; B3 may change for WebSocket
    head_timeout = HEAD_TIMEOUT
    body_timeout = BODY_TIMEOUT
    read_deadline = None            # time.monotonic() value, or None (no overall deadline)

    # The audit log replaces the default per-request stderr log.
    def log_message(self, format, *args):
        pass

    def setup(self):
        # One deadline covers the TLS handshake, the request line and every header.
        self.read_deadline = time.monotonic() + self.head_timeout
        # With TLS, the handshake runs here (in the request thread) with a timeout, not in
        # the accept loop, so a slow client cannot stall other connections.
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(min(self.timeout, self.head_timeout))
            self.request.do_handshake()
        super().setup()
        self.rfile.close()   # the plain makefile() reader; replaced by the deadline reader
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, self),
                                       io.DEFAULT_BUFFER_SIZE)

    def _clear_deadline(self):
        self.read_deadline = None
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass

    def send_error(self, code, message=None, explain=None):
        # Used by http.server for malformed requests and unknown methods: keep it JSON.
        try:
            self._send_json(code, {"error": "bad request" if code < 500 else "error"})
        except OSError:
            pass

    def do_GET(self): self._handle()
    def do_POST(self): self._handle()
    def do_PUT(self): self._handle()
    def do_PATCH(self): self._handle()
    def do_DELETE(self): self._handle()
    def do_HEAD(self): self._handle()
    def do_OPTIONS(self): self._handle()

    def _send_json(self, status, body):
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        retry = retry_after_seconds(body) if status == 429 else None
        if retry is not None:
            self.send_header("Retry-After", str(retry))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self.close_connection = True

    def _read_body(self):
        """Return (body, error_status). Body is parsed JSON or None."""
        if self.headers.get("Transfer-Encoding"):
            return None, 411   # chunked bodies are not accepted: send Content-Length
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, None
        try:
            length = int(raw_len)
        except ValueError:
            return None, 400
        if length < 0:
            return None, 400
        if length > MAX_BODY:
            return None, 413
        if length == 0:
            return None, None
        self.read_deadline = time.monotonic() + self.body_timeout
        try:
            raw = self.rfile.read(length)
        except (TimeoutError, OSError):
            return None, 408
        finally:
            self._clear_deadline()
        if len(raw) != length:
            return None, 400
        try:
            return json.loads(raw), None
        except (ValueError, UnicodeDecodeError):
            return None, 400

    def _front_door(self, path):
        """Checks made before whois (SR1 F1). Returns (code, reason) for a refusal, or None.

        - The Host header must name this server: listen_host, the bound address or a
          configured `host_names` entry, with no port or this server's port. A DNS-rebound
          page sends its own name and is refused here.
        - Every path but /health is refused when the request carries a browser-only header
          (Origin, Sec-Fetch-*), reads and the WebSocket upgrade included.
        """
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return "host_not_allowed", ("host header missing" if not hosts else "host header repeated")
        names = getattr(self.server, "allowed_host_names", frozenset())
        ports = getattr(self.server, "allowed_host_ports", frozenset())
        if not host_allowed(hosts[0], names, ports):
            return "host_not_allowed", "host not allowed"
        if path != auth.HEALTH_PATH:
            h = browser_header(self.headers)
            if h is not None:
                return "browser_origin", f"browser request refused ({h} header)"
        return None

    def _handle(self):
        self._clear_deadline()                        # the head is in
        app = self.server.app
        peer_ip = self.client_address[0]
        target = self.path
        path = urllib.parse.urlsplit(target).path if len(target) <= MAX_PATH else target[:64]
        rec = {"peer": peer_ip, "method": _cap(self.command, 16), "path": _cap(path),
               "server_id": app.config.server_id}
        if isinstance(self.client_address, LocalAddress):     # LS1: say which uid called
            rec["uid"] = self.client_address.uid

        refusal = self._front_door(path)
        if refusal is not None:
            hosts = self.headers.get_all("Host") or [None]
            rec.update(event="request.refused", code=refusal[0], status=403, reason=refusal[1],
                       host=_cap(hosts[0], 100))
            for h in BROWSER_HEADERS[:2]:
                if self.headers.get(h) is not None:
                    rec[h.lower().replace("-", "_")] = _cap(self.headers.get(h), 100)
            app.audit_refusal(rec)
            self._send_json(403, FORBIDDEN)
            return

        outcome = app.authorize(self, path)           # once, before routing, every request
        ident = outcome.identity
        rec.update(user=_cap(getattr(ident, "user", None)), node=_cap(getattr(ident, "node", None)),
                   node_name=_cap(getattr(ident, "name", None)),
                   tags=[_cap(t) for t in list(getattr(ident, "tags", ()) or ())[:16]],
                   device=outcome.caller.device_name if outcome.caller else None)

        if not outcome.allowed:
            rec.update(status=403, reason=_cap(outcome.reason))
            app.audit_refusal(rec)
            self._send_json(403, FORBIDDEN)
            return

        if path == STREAM_PATH and app.stream is not None:
            return self._handle_stream(app, outcome.caller, rec)

        status, body, reason = self._dispatch(app, outcome.caller, target, path)
        rec.update(status=status, reason=_cap(reason))
        try:
            app.audit.append(rec)
        except Exception as e:
            sys.stderr.write(f"console-bridge: audit write failed: {e}\n")
            if path != auth.HEALTH_PATH:
                status, body = (403, FORBIDDEN) if status == 403 else (503, {"error": "unavailable"})
        self._send_json(status, body)

    def _handle_stream(self, app, caller, rec):
        """WebSocket upgrade for an already authorized caller (B3).

        Devices only; requests with an Origin header (browsers) are refused, so a web page open
        on a listed device cannot read terminals. The audit line is written before switching.
        """
        status, body, reason = None, None, None
        if caller.role != auth.ROLE_DEVICE:
            status, body, reason = 403, FORBIDDEN, "stream: devices only"
        elif self.headers.get("Origin") is not None:
            status, body, reason = 403, FORBIDDEN, "stream: Origin header (browser) refused"
        elif not getattr(app.stream, "accepting", True):
            status, body, reason = 503, {"error": "unavailable"}, "stream: shutting down"
        else:
            try:
                key = websocket.check_handshake(self.command, self.headers)
            except websocket.HandshakeError as e:
                status, body, reason = e.status, {"error": "bad request"}, f"stream: {e.reason}"
        if status is None:
            rec.update(status=101, reason=None, event="stream.upgrade")
            try:
                app.audit.append(rec)
            except Exception as e:
                sys.stderr.write(f"console-bridge: audit write failed: {e}\n")
                self._send_json(503, {"error": "unavailable"})
                return
            self.close_connection = True
            self.wfile.write(websocket.handshake_response(key))
            app.stream.serve(self.request, caller, self.client_address,
                             initial=self._take_buffered())
            return
        rec.update(status=status, reason=reason)
        try:
            app.audit.append(rec)
        except Exception as e:
            sys.stderr.write(f"console-bridge: audit write failed: {e}\n")
            if status != 403:
                status, body = 503, {"error": "unavailable"}
        self._send_json(status, body)

    def _take_buffered(self):
        """Bytes the client sent after its headers that rfile already buffered."""
        out = b""
        try:
            self.request.settimeout(0.0)
            while len(out) < 1024 * 1024:
                chunk = self.rfile.read1(65536)
                if not chunk:
                    break
                out += chunk
        except (OSError, ValueError):
            pass
        return out

    def _dispatch(self, app, caller, target, path):
        """Run the route for an authorized caller. Returns (status, body, reason)."""
        if len(target) > MAX_PATH:
            return 414, {"error": "uri too long"}, "uri too long"
        handler, params, miss = app.router.resolve(self.command if self.command != "HEAD" else "GET", path)
        if handler is None:
            return miss, {"error": "not found" if miss == 404 else "method not allowed"}, None
        body, err = self._read_body()
        if err:
            return err, {"error": "bad request" if err != 413 else "body too large"}, f"body {err}"
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query, keep_blank_values=True)
        ctx = RequestContext(method=self.command, path=path, query=query, body=body,
                             caller=caller, peer_ip=self.client_address[0],
                             headers=self.headers, app=app, params=params)
        try:
            status, resp = handler(ctx)
        except Exception as e:
            sys.stderr.write(f"console-bridge: handler error on {path}: {type(e).__name__}: {e}\n")
            return 500, {"error": "internal"}, f"handler error: {type(e).__name__}"
        if not isinstance(resp, dict):
            return 500, {"error": "internal"}, "handler returned a non-dict"
        return status, resp, None


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    max_connections = MAX_CONNECTIONS
    max_connections_per_ip = MAX_CONNECTIONS_PER_IP

    def __init__(self, address, app, family, allow_loopback_peers=False):
        self.address_family = family
        self.app = app
        self.allow_loopback_peers = allow_loopback_peers
        self._conn_lock = threading.Lock()
        self._conn_total = 0
        self._conn_by_ip = {}
        super().__init__(address, BridgeHandler)
        # Host header names this server answers to (SR1 F1): the configured listen address,
        # the address actually bound (differs only in tests) and the `host_names` list.
        bound_host, bound_port = self.server_address[:2]
        cfg = app.config
        self.allowed_host_names = frozenset(
            normalise_host_name(n) for n in
            (cfg.listen_host, bound_host) + tuple(getattr(cfg, "host_names", ()) or ()))
        self.allowed_host_ports = frozenset((cfg.listen_port, bound_port))

    # ---- connection admission (SR1 F4): runs in the accept loop, before any thread starts
    def _peer_in_range(self, ip):
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            return False
        if addr.version == 6 and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if addr.is_loopback:
            return self.allow_loopback_peers
        return addr in (VPN_V4 if addr.version == 4 else VPN_V6)

    def connection_counts(self):
        with self._conn_lock:
            return self._conn_total, dict(self._conn_by_ip)

    def _admit(self, ip):
        with self._conn_lock:
            if self._conn_total >= self.max_connections:
                return False
            if self._conn_by_ip.get(ip, 0) >= self.max_connections_per_ip:
                return False
            self._conn_total += 1
            self._conn_by_ip[ip] = self._conn_by_ip.get(ip, 0) + 1
            return True

    def _release(self, ip):
        with self._conn_lock:
            self._conn_total -= 1
            n = self._conn_by_ip.get(ip, 0) - 1
            if n > 0:
                self._conn_by_ip[ip] = n
            else:
                self._conn_by_ip.pop(ip, None)

    def process_request(self, request, client_address):
        ip = client_address[0]
        if not self._peer_in_range(ip) or not self._admit(ip):
            # Closed at once: no thread, no read, no whois. Counted for the per-minute summary.
            self.app.refusals.note_connection(ip)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(ip)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(client_address[0])

    def service_actions(self):
        # Runs in the serve_forever loop: write refusal summaries even when the flood stops.
        super().service_actions()
        try:
            self.app.flush_refusal_summaries()
        except Exception:
            pass

    def handle_error(self, request, client_address):
        # Short line instead of a traceback (TLS handshake failures, client resets, ...).
        exc = sys.exc_info()[1]
        sys.stderr.write(f"console-bridge: connection error from {client_address[0]}: "
                         f"{type(exc).__name__}\n")


def make_tls_context(cert_path, key_path, load=True):
    """Server TLS context, TLS 1.2 minimum. `load=False` skips loading files (unit tests)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.options |= ssl.OP_NO_COMPRESSION
    if load:
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return ctx


def make_server(app, host=None, port=None, allow_loopback_for_tests=False, tls_context=None):
    """Bind (but don't start) the server. Host/port default to the config.

    Raises ConfigError when the address is not allowed, BindError when the bind fails.
    """
    host = app.config.listen_host if host is None else host
    port = app.config.listen_port if port is None else port
    ip = check_bind_address(host, allow_loopback_for_tests=allow_loopback_for_tests)
    if port == 0 and not allow_loopback_for_tests:
        raise ConfigError("port 0 is for tests only")
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        srv = BridgeHTTPServer((str(ip), port), app, family,
                               allow_loopback_peers=bool(allow_loopback_for_tests))
    except OSError as e:
        hint = ""
        if e.errno == errno.EADDRNOTAVAIL:  # 99 on Linux, 49 on macOS
            hint = " (that address is not on this host: is VPN up, and is it this server's vpn IP?)"
        elif e.errno == errno.EADDRINUSE:  # 98 on Linux, 48 on macOS
            hint = " (the port is already in use)"
        raise BindError(f"cannot bind {host}:{port}: {e.strerror or e}{hint}")
    if tls_context is None and app.config.tls:
        try:
            tls_context = make_tls_context(app.config.tls_cert, app.config.tls_key)
        except (OSError, ssl.SSLError) as e:
            srv.server_close()
            raise BindError(f"cannot load TLS certificate/key: {e}")
    if tls_context is not None:
        srv.socket = tls_context.wrap_socket(srv.socket, server_side=True,
                                             do_handshake_on_connect=False)
    srv.tls = tls_context is not None
    return srv


def describe(srv):
    host, port = srv.server_address[:2]
    scheme = "https" if srv.tls else "http"
    h = f"[{host}]" if ipaddress.ip_address(host).version == 6 else host
    return f"{scheme}://{h}:{port}"
