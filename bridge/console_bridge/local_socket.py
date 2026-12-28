"""LS1 (decision 14.32): the bridge's second, local-only listener on a Unix socket.

The Mac app sees the Mac's own agents through this socket: the bridge refuses its own vpn
node, and a Mac can't reach its own vpn IP. It is off by default (`bridge.json`
`"local_socket": {"enabled": true, "path": "/abs/path"}` turns it on).

- Same `BridgeHandler`, same `BridgeApp`: same routes, same tiers, same `read_only` switch.
- Who may call: only the uid running the bridge, read from the kernel for each connection
  (Linux `SO_PEERCRED`; macOS `LOCAL_PEERCRED`, a `struct xucred`). Any other platform, or any
  error reading it, is a refusal (fail closed). No vpn whois is done here.
- The caller is one fixed device ("local", node "local:uid:<uid>"); see `server.authorize_local`.
- Host header: only `localhost`, without a port. The browser guard is unchanged.
- Start-up refuses (LocalSocketError) unless the parent folder is a real folder owned by us
  with no group/other permission bits, and unless the path is free or holds a stale socket of
  ours. The socket is chmod 0600 and checked after the bind; on shutdown it is unlinked only if
  it is still the same inode.
"""
import os
import socket
import socketserver
import stat
import struct
import sys
import threading

from .server import (MAX_CONNECTIONS, MAX_CONNECTIONS_PER_IP, BridgeHandler, BridgeHTTPServer,
                     LocalAddress)

# macOS <sys/un.h> / <sys/ucred.h>
SOL_LOCAL = 0
LOCAL_PEERCRED = 1
XUCRED_VERSION = 0
XU_NGROUPS = 16
# struct xucred { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; }
# Native byte order, explicit padding: 4 + 4 + 2 + 2 (pad) + 64 = 76 bytes.
XUCRED_FMT = "=IIhxx%dI" % XU_NGROUPS
XUCRED_SIZE = struct.calcsize(XUCRED_FMT)
# Linux struct ucred { pid_t pid; uid_t uid; gid_t gid; }
UCRED_FMT = "=iII"
UCRED_SIZE = struct.calcsize(UCRED_FMT)

HOST_NAME = "localhost"


class PeerCredError(Exception):
    """The peer's credentials could not be read or are not acceptable. Always a refusal."""


class LocalSocketError(Exception):
    """The local socket cannot be set up safely; the bridge refuses to start."""


def _our_uid():
    return os.getuid()


# ---- peer credentials -----------------------------------------------------------------------
def parse_xucred(buf):
    """The peer uid from a macOS `struct xucred` (as LOCAL_PEERCRED returns it).

    Raises PeerCredError on a short buffer, a version other than XUCRED_VERSION (0), or a
    group count outside 0..16.
    """
    if not isinstance(buf, (bytes, bytearray)):
        raise PeerCredError("xucred: not bytes")
    if len(buf) < XUCRED_SIZE:
        raise PeerCredError("xucred: short buffer (%d of %d bytes)" % (len(buf), XUCRED_SIZE))
    version, uid, ngroups = struct.unpack_from(XUCRED_FMT, buf)[:3]
    if version != XUCRED_VERSION:
        raise PeerCredError("xucred: version %d, expected %d" % (version, XUCRED_VERSION))
    if not 0 <= ngroups <= XU_NGROUPS:
        raise PeerCredError("xucred: bad group count %d" % ngroups)
    return uid


def parse_ucred(buf):
    """The peer uid from a Linux `struct ucred` (SO_PEERCRED)."""
    if not isinstance(buf, (bytes, bytearray)) or len(buf) != UCRED_SIZE:
        raise PeerCredError("ucred: wrong size")
    _pid, uid, _gid = struct.unpack(UCRED_FMT, buf)
    if uid == 0xFFFFFFFF:            # (uid_t)-1: no credentials
        raise PeerCredError("ucred: no uid")
    return uid


def peer_uid(sock, platform=None):
    """The uid of the process on the other end of a connected AF_UNIX socket.

    Linux: SO_PEERCRED. macOS: getsockopt(SOL_LOCAL, LOCAL_PEERCRED), what getpeereid uses.
    Any other platform, or any error: PeerCredError (the caller refuses).
    """
    plat = platform or sys.platform
    try:
        if getattr(sock, "family", None) != socket.AF_UNIX:
            raise PeerCredError("not a Unix socket")
        if plat.startswith("linux"):
            return parse_ucred(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, UCRED_SIZE))
        if plat == "darwin":
            return parse_xucred(sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, XUCRED_SIZE))
    except PeerCredError:
        raise
    except Exception as e:
        raise PeerCredError("%s: %s" % (type(e).__name__, e))
    raise PeerCredError("no peer-credential check on platform %r" % plat)


def platform_supported(platform=None):
    plat = platform or sys.platform
    return hasattr(socket, "AF_UNIX") and (plat.startswith("linux") or plat == "darwin")


# ---- start-up safety ------------------------------------------------------------------------
def _kind(st):
    m = st.st_mode
    if stat.S_ISLNK(m):
        return "a symlink"
    if stat.S_ISDIR(m):
        return "a directory"
    if stat.S_ISREG(m):
        return "a regular file"
    if stat.S_ISSOCK(m):
        return "a socket owned by uid %d" % st.st_uid
    return "a special file"


def check_parent(parent, uid=None, log=None):
    """Make sure the socket's folder is private to us; create it (0700) if it is missing and
    its own parent is a folder of ours. Raises LocalSocketError."""
    uid = _our_uid() if uid is None else uid
    try:
        st = os.lstat(parent)
    except FileNotFoundError:
        grand = os.path.dirname(parent)
        try:
            gst = os.lstat(grand)
        except OSError:
            raise LocalSocketError("local socket: folder %s does not exist, and neither does %s"
                                   % (parent, grand))
        if not stat.S_ISDIR(gst.st_mode) or gst.st_uid != uid:
            raise LocalSocketError("local socket: will not create %s: %s is not a folder owned "
                                   "by uid %d" % (parent, grand, uid))
        try:
            os.mkdir(parent, 0o700)
        except OSError as e:
            raise LocalSocketError("local socket: cannot create %s: %s" % (parent, e.strerror or e))
        if log:
            log("console-bridge: local socket: created folder %s (0700)" % parent)
        st = os.lstat(parent)
    except OSError as e:
        raise LocalSocketError("local socket: cannot check folder %s: %s" % (parent, e.strerror or e))
    if stat.S_ISLNK(st.st_mode):
        raise LocalSocketError("local socket: folder %s is a symlink; it must be a real folder"
                               % parent)
    if not stat.S_ISDIR(st.st_mode):
        raise LocalSocketError("local socket: %s is not a folder" % parent)
    if st.st_uid != uid:
        raise LocalSocketError("local socket: folder %s is owned by uid %d, not the bridge's uid %d"
                               % (parent, st.st_uid, uid))
    if st.st_mode & 0o077:
        raise LocalSocketError("local socket: folder %s has group or other permissions (mode %04o); "
                               "it must be 0700" % (parent, stat.S_IMODE(st.st_mode)))


def clear_path(path, uid=None, log=None):
    """Remove a stale socket of ours at `path`; refuse anything else there. A socket that
    still answers (another bridge running) is refused too. Raises LocalSocketError."""
    uid = _our_uid() if uid is None else uid
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as e:
        raise LocalSocketError("local socket: cannot check %s: %s" % (path, e.strerror or e))
    if not (stat.S_ISSOCK(st.st_mode) and st.st_uid == uid):
        raise LocalSocketError("local socket: refusing to start: %s exists and is %s"
                               % (path, _kind(st)))
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(1.0)
        probe.connect(path)
    except OSError:
        live = False
    else:
        live = True
    finally:
        probe.close()
    if live:
        raise LocalSocketError("local socket: refusing to start: something is listening on %s "
                               "(is another bridge running?)" % path)
    try:
        os.unlink(path)
    except OSError as e:
        raise LocalSocketError("local socket: cannot remove stale socket %s: %s"
                               % (path, e.strerror or e))
    if log:
        log("console-bridge: local socket: removed stale socket %s" % path)


# ---- the server -----------------------------------------------------------------------------
class LocalSocketServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A Unix-socket server with the bridge's handler and app. Use `make_local_server`."""

    daemon_threads = True
    request_queue_size = 16
    max_connections = MAX_CONNECTIONS
    max_connections_per_ip = MAX_CONNECTIONS_PER_IP
    tls = False
    # The Host header rule on this listener: `localhost`, no port.
    allowed_host_names = frozenset({HOST_NAME})
    allowed_host_ports = frozenset()

    # Connection admission and error lines: the vpn server's own code.
    _admit = BridgeHTTPServer._admit
    _release = BridgeHTTPServer._release
    connection_counts = BridgeHTTPServer.connection_counts
    handle_error = BridgeHTTPServer.handle_error

    def __init__(self, path, app, log=None):
        self.app = app
        self.path = path
        self.log = log or (lambda msg: sys.stderr.write(msg + "\n"))
        self._conn_lock = threading.Lock()
        self._conn_total = 0
        self._conn_by_ip = {}
        self._ident = None           # (st_dev, st_ino) of the socket file we made
        super().__init__(path, BridgeHandler, bind_and_activate=False)
        try:
            uid = _our_uid()
            check_parent(os.path.dirname(path), uid, self.log)
            clear_path(path, uid, self.log)
            try:
                self.server_bind()
            except OSError as e:
                raise LocalSocketError("local socket: cannot bind %s: %s" % (path, e.strerror or e))
            st0 = os.lstat(path)
            self._ident = (st0.st_dev, st0.st_ino)
            os.chmod(path, 0o600)
            st = os.lstat(path)
            if (not stat.S_ISSOCK(st.st_mode) or st.st_uid != uid
                    or stat.S_IMODE(st.st_mode) != 0o600
                    or (st.st_dev, st.st_ino) != self._ident):
                raise LocalSocketError("local socket: %s is not a 0600 socket of uid %d after the "
                                       "bind (mode %04o, uid %d)"
                                       % (path, uid, stat.S_IMODE(st.st_mode), st.st_uid))
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def get_request(self):
        sock, _addr = self.socket.accept()
        try:
            uid, err = peer_uid(sock), None
        except PeerCredError as e:
            uid, err = None, str(e)[:200]
        except Exception as e:                 # anything unexpected: refuse
            uid, err = None, type(e).__name__
        return sock, LocalAddress(uid, err)

    def process_request(self, request, client_address):
        ip = client_address[0]
        if not self._admit(ip):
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
        super().service_actions()
        try:
            self.app.flush_refusal_summaries()
        except Exception:
            pass

    def server_close(self):
        super().server_close()
        self._remove_socket_file()

    def _remove_socket_file(self):
        ident, self._ident = self._ident, None
        if ident is None:
            return
        try:
            st = os.lstat(self.path)
        except OSError:
            return
        if stat.S_ISSOCK(st.st_mode) and (st.st_dev, st.st_ino) == ident:
            try:
                os.unlink(self.path)
            except OSError as e:
                self.log("console-bridge: local socket: cannot remove %s: %s"
                         % (self.path, e.strerror or e))
        else:
            self.log("console-bridge: local socket: %s is no longer our socket; left in place"
                     % self.path)


def make_local_server(app, path=None, log=None):
    """Bind (but don't start) the local socket listener. Raises LocalSocketError."""
    path = app.config.local_socket_path if path is None else path
    if not path:
        raise LocalSocketError("local socket: no path configured (local_socket.path)")
    if not platform_supported():
        raise LocalSocketError("local socket: no peer-credential check on platform %r; refusing"
                               % sys.platform)
    try:
        return LocalSocketServer(path, app, log=log)
    except LocalSocketError:
        raise
    except OSError as e:
        raise LocalSocketError("local socket: cannot set up %s: %s" % (path, e.strerror or e))


def describe(srv):
    return "unix:%s" % srv.path


def describe_config(config):
    """The line `serve` and `check-config` print."""
    if getattr(config, "local_socket_enabled", False) and getattr(config, "local_socket_path", None):
        return "local socket: %s" % config.local_socket_path
    return "local socket: off"
