"""LS1 (decision 14.32): the local-only Unix-socket listener.

Every socket lives in a temp folder; nothing listens on any network address except the
existing tests' 127.0.0.1 port 0. No vpn, no real config.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import base64
import http.client
import io
import json
import os
import shutil
import signal
import socket
import stat
import struct
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

from console_bridge import app as app_mod
from console_bridge import local_socket as ls
from console_bridge import streaming
from console_bridge import websocket as w
from console_bridge.cli import main as cli_main
from console_bridge.config import ConfigError, parse_config
from console_bridge.devices import Device, save_devices
from console_bridge.herdr_client import HerdrClient
from console_bridge.server import BridgeApp, LocalAddress, make_server

from tests.fake_herdr import FakeHerdr
from tests.test_control import (IDLE, PERM, PERM_HASH, Clock, FakeNotifier, make_snapshot)
from tests.test_control_routes import DEPT_JSON, IPHONE, write
from tests.test_herdr_input import InputFakeHerdr
from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config
from tests.test_streaming import ServerStreamBase
from tests.test_websocket import WSClient

UID = os.getuid()
HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- helpers
def short_tmp(test):
    """A fresh 0700 temp folder with a short path (sun_path limits)."""
    d = tempfile.mkdtemp(prefix="ls1-", dir="/tmp")
    test.addCleanup(shutil.rmtree, d, ignore_errors=True)
    return d


def unix_request(path, method, target, body=None, headers=None, host="localhost"):
    """One HTTP request over the Unix socket. Returns (status, parsed JSON or None)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(path)
        data = json.dumps(body).encode() if body is not None else b""
        h = {}
        if host is not None:
            h["Host"] = host
        if body is not None:
            h["Content-Type"] = "application/json"
            h["Content-Length"] = str(len(data))
        h.update(headers or {})
        req = "%s %s HTTP/1.1\r\n" % (method, target) + "".join(
            "%s: %s\r\n" % (k, v) for k, v in h.items()) + "\r\n"
        s.sendall(req.encode() + data)
        resp = http.client.HTTPResponse(s)
        resp.begin()
        out = resp.read()
        return resp.status, (json.loads(out) if out else None)
    finally:
        s.close()


def unix_ws_connect(path, headers=None, host="localhost"):
    """WebSocket upgrade over the Unix socket. Returns (WSClient or None, status)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(path)
    key = base64.b64encode(os.urandom(16)).decode()
    h = {"Host": host, "Upgrade": "websocket", "Connection": "Upgrade",
         "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"}
    h.update(headers or {})
    req = "GET /v1/stream HTTP/1.1\r\n" + "".join(
        "%s: %s\r\n" % (k, v) for k, v in h.items() if v is not None) + "\r\n"
    s.sendall(req.encode())
    head = b""
    while b"\r\n\r\n" not in head:
        c = s.recv(1)
        if not c:
            break
        head += c
    status = int(head.split(b" ", 2)[1]) if head else None
    if status != 101:
        s.close()
        return None, status
    accept = [l for l in head.decode().split("\r\n") if l.lower().startswith("sec-websocket-accept:")]
    assert accept and accept[0].split(":", 1)[1].strip() == w.accept_key(key)
    return WSClient(s), status


def read_audit(audit_dir):
    out = []
    if not os.path.isdir(audit_dir):
        return out
    for name in sorted(os.listdir(audit_dir)):
        with open(os.path.join(audit_dir, name)) as f:
            out += [json.loads(l) for l in f]
    return out


def start_local(test, app, path, log=None):
    srv = ls.make_local_server(app, path, log=log or (lambda msg: None))
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()

    def stop():
        srv.shutdown()
        th.join(5)
        srv.server_close()
    test.addCleanup(stop)
    return srv


class FakeSock:
    family = socket.AF_UNIX

    def __init__(self, buf=None, exc=None):
        self.buf, self.exc, self.asked = buf, exc, []

    def getsockopt(self, level, opt, size):
        self.asked.append((level, opt, size))
        if self.exc:
            raise self.exc
        return self.buf


def xucred(uid, version=0, ngroups=1):
    return struct.pack(ls.XUCRED_FMT, version, uid, ngroups, 20, *([0] * 15))


# ---------------------------------------------------------------- config
class ConfigTests(unittest.TestCase):
    def cfg(self, **over):
        return make_config("/tmp/ls1-not-used", **over)

    def test_absent_means_off(self):
        c = self.cfg()
        self.assertEqual((c.local_socket_enabled, c.local_socket_path), (False, None))
        self.assertEqual(ls.describe_config(c), "local socket: off")

    def test_enabled_with_path(self):
        c = self.cfg(local_socket={"enabled": True, "path": "/tmp/x/bridge.sock"})
        self.assertEqual((c.local_socket_enabled, c.local_socket_path), (True, "/tmp/x/bridge.sock"))
        self.assertEqual(ls.describe_config(c), "local socket: /tmp/x/bridge.sock")

    def test_disabled_with_path_is_off(self):
        c = self.cfg(local_socket={"enabled": False, "path": "/tmp/x/bridge.sock"})
        self.assertFalse(c.local_socket_enabled)
        self.assertEqual(ls.describe_config(c), "local socket: off")
        self.assertFalse(self.cfg(local_socket={}).local_socket_enabled)

    def test_tilde_expanded(self):
        c = self.cfg(local_socket={"enabled": True, "path": "~/b/bridge.sock"})
        self.assertEqual(c.local_socket_path, os.path.join(os.path.expanduser("~"), "b", "bridge.sock"))

    def test_path_length_limit(self):
        base = "/tmp/"
        ok = base + "a" * (103 - len(base))
        self.assertEqual(len(ok.encode()), 103)
        self.assertEqual(self.cfg(local_socket={"enabled": True, "path": ok}).local_socket_path, ok)
        for bad in (ok + "a", base + "é" * 50):     # 104 bytes; 105 bytes in UTF-8
            with self.subTest(n=len(bad.encode())), self.assertRaises(ConfigError) as cm:
                self.cfg(local_socket={"enabled": True, "path": bad})
            self.assertIn("103 bytes", str(cm.exception))

    def test_bad_values(self):
        for bad in ({"enabled": True}, {"enabled": "yes", "path": "/tmp/a.sock"},
                    {"enabled": True, "path": "rel/a.sock"}, {"enabled": True, "path": ""},
                    {"enabled": True, "path": "/tmp/a\x00.sock"}, {"enabled": True, "path": 5},
                    {"enabled": True, "path": "/tmp/../a.sock"}, {"enabled": True, "path": "/"},
                    {"enabled": True, "path": "/tmp/a.sock", "mode": 384},
                    True, "/tmp/a.sock", ["/tmp/a.sock"]):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.cfg(local_socket=bad)

    def test_example_file_has_it_off_at_the_mac_path(self):
        with open(os.path.join(HERE, "..", "examples", "bridge.example.json")) as f:
            data = json.load(f)
        self.assertIs(data["local_socket"]["enabled"], False)
        self.assertEqual(data["local_socket"]["path"], "~/.agent-console/bridge/bridge.sock")
        c = parse_config(data)
        self.assertFalse(c.local_socket_enabled)

    def check_config(self, **over):
        tmp = short_tmp(self)
        d = {"server_id": "linux", "listen_host": "100.100.100.1", "listen_port": 8765,
             "owner_login": OWNER, "self_node": SELF, "peer_nodes": [PEER],
             "devices_path": os.path.join(tmp, "devices.json"), "audit_dir": os.path.join(tmp, "audit")}
        d.update(over)
        path = os.path.join(tmp, "bridge.json")
        with open(path, "w") as f:
            json.dump(d, f)
        out = io.StringIO()
        with redirect_stderr(io.StringIO()):
            code = cli_main(["--config", path, "check-config"], whois=StubWhois(), out=out)
        return code, out.getvalue(), tmp

    def test_check_config_off(self):
        code, out, tmp = self.check_config()
        self.assertEqual(code, 0)
        self.assertIn("local socket: off\n", out)

    def test_check_config_on_prints_path_and_makes_nothing(self):
        code, out, tmp = self.check_config(
            local_socket={"enabled": True, "path": "/tmp/ls1-never-made/bridge.sock"})
        self.assertEqual(code, 0)
        self.assertIn("local socket: /tmp/ls1-never-made/bridge.sock\n", out)
        self.assertFalse(os.path.exists("/tmp/ls1-never-made"))


# ---------------------------------------------------------------- peer credentials
class PeerCredTests(unittest.TestCase):
    def test_xucred_our_uid(self):
        self.assertEqual(ls.XUCRED_SIZE, 76)
        self.assertEqual(ls.parse_xucred(xucred(UID)), UID)
        sock = FakeSock(xucred(UID))
        self.assertEqual(ls.peer_uid(sock, platform="darwin"), UID)
        self.assertEqual(sock.asked, [(0, 1, 76)])          # SOL_LOCAL, LOCAL_PEERCRED

    def test_xucred_other_uid_is_refused(self):
        other = UID + 1
        uid = ls.peer_uid(FakeSock(xucred(other)), platform="darwin")
        self.assertEqual(uid, other)
        app = BridgeApp(make_config("/tmp/ls1-not-used"), whois=StubWhois(), devices=object(),
                        audit=object())
        out = app.authorize_local(LocalAddress(uid))
        self.assertFalse(out.allowed)
        self.assertEqual(out.reason, "local: wrong uid %d" % other)

    def test_xucred_bad_version_short_buffer_bad_groups(self):
        for buf in (xucred(UID, version=1), xucred(UID)[:75], b"", xucred(UID, ngroups=17),
                    xucred(UID, ngroups=-1)):
            with self.subTest(n=len(buf)), self.assertRaises(ls.PeerCredError):
                ls.parse_xucred(buf)
            with self.subTest(n=len(buf)), self.assertRaises(ls.PeerCredError):
                ls.peer_uid(FakeSock(buf), platform="darwin")

    def test_getsockopt_error_and_other_platforms_refused(self):
        with self.assertRaises(ls.PeerCredError):
            ls.peer_uid(FakeSock(exc=OSError(22, "Invalid argument")), platform="darwin")
        with self.assertRaises(ls.PeerCredError):
            ls.peer_uid(FakeSock(exc=OSError(22, "Invalid argument")), platform="linux")
        for plat in ("win32", "freebsd14", "sunos5", "cygwin"):
            with self.subTest(plat=plat), self.assertRaises(ls.PeerCredError):
                ls.peer_uid(FakeSock(xucred(UID)), platform=plat)
            self.assertFalse(ls.platform_supported(plat))
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(tcp.close)
        with self.assertRaises(ls.PeerCredError):
            ls.peer_uid(tcp, platform="linux")

    def test_linux_ucred_real_socketpair(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertEqual(ls.peer_uid(a, platform="linux"), UID)
        with self.assertRaises(ls.PeerCredError):
            ls.parse_ucred(b"\x00" * 4)
        with self.assertRaises(ls.PeerCredError):
            ls.parse_ucred(struct.pack(ls.UCRED_FMT, 1, 0xFFFFFFFF, 0))

    def test_authorize_local_refuses_missing_uid(self):
        app = BridgeApp(make_config("/tmp/ls1-not-used"), whois=StubWhois(), devices=object(),
                        audit=object())
        for addr in (LocalAddress(None, "boom"), LocalAddress("1000"), LocalAddress(True)):
            out = app.authorize_local(addr)
            self.assertFalse(out.allowed)
        ok = app.authorize_local(LocalAddress(UID))
        self.assertTrue(ok.allowed)
        self.assertEqual((ok.caller.role, ok.caller.device_name, ok.caller.node),
                         ("device", "local", "local:uid:%d" % UID))

    def test_tcp_address_never_takes_the_local_path(self):
        app = BridgeApp(make_config("/tmp/ls1-not-used"), whois=StubWhois(), devices=object(),
                        audit=object())
        self.assertEqual(LocalAddress(UID), ("local", 0))
        with mock.patch.object(app, "authorize_local") as al:
            fake = type("H", (), {"client_address": ("local", 0), "command": "GET", "path": "/health"})()
            app.authorize(fake, "/health")
            al.assert_not_called()
        for addr in ("", None, ("x",)):
            fake = type("H", (), {"client_address": addr, "command": "GET", "path": "/health"})()
            out = app.authorize(fake, "/health")
            self.assertFalse(out.allowed)
            self.assertEqual(out.reason, "no peer address")


# ---------------------------------------------------------------- start-up safety
class StartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = short_tmp(self)
        self.dir = os.path.join(self.tmp, "s")
        os.mkdir(self.dir, 0o700)
        self.path = os.path.join(self.dir, "b.sock")
        self.app = BridgeApp(make_config(self.tmp), whois=StubWhois())
        self.logs = []

    def make(self, path=None):
        srv = ls.make_local_server(self.app, path or self.path, log=self.logs.append)
        self.addCleanup(srv.server_close)
        return srv

    def refused(self, path=None, contains=None):
        with self.assertRaises(ls.LocalSocketError) as cm:
            self.make(path)
        if contains:
            self.assertIn(contains, str(cm.exception))
        return str(cm.exception)

    def test_socket_is_0600_and_removed_on_close(self):
        srv = self.make()
        st = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(st.st_uid, UID)
        srv.server_close()
        self.assertFalse(os.path.lexists(self.path))

    def test_parent_with_group_or_other_bits(self):
        for mode in (0o750, 0o701, 0o710, 0o777, 0o720):
            os.chmod(self.dir, mode)
            with self.subTest(mode=oct(mode)):
                self.refused(contains="group or other permissions")
        self.assertFalse(os.path.lexists(self.path))

    def test_parent_is_symlink(self):
        link = os.path.join(self.tmp, "l")
        os.symlink(self.dir, link)
        self.refused(os.path.join(link, "b.sock"), contains="is a symlink")

    def test_parent_owned_by_another_uid(self):
        with mock.patch.object(ls, "_our_uid", return_value=UID + 1):
            msg = self.refused(contains="owned by uid %d" % UID)
        self.assertIn("not the bridge's uid %d" % (UID + 1), msg)

    def test_parent_owned_by_another_uid_via_lstat(self):
        real = os.lstat

        def fake_lstat(p, *a, **kw):
            st = real(p, *a, **kw)
            if p == self.dir:
                vals = list(st)
                vals[stat.ST_UID] = UID + 7
                return os.stat_result(vals)
            return st
        with mock.patch.object(ls.os, "lstat", side_effect=fake_lstat):
            self.refused(contains="owned by uid %d" % (UID + 7))

    def test_parent_not_a_folder(self):
        f = os.path.join(self.tmp, "file")
        write(f, "x")
        self.refused(os.path.join(f, "b.sock"), contains="is not a folder")

    def test_missing_parent_created_0700(self):
        p = os.path.join(self.tmp, "new", "b.sock")
        srv = self.make(p)
        st = os.lstat(os.path.join(self.tmp, "new"))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o700)
        self.assertTrue(stat.S_ISSOCK(os.lstat(p).st_mode))
        self.assertTrue(any("created folder" in m for m in self.logs))
        srv.server_close()

    def test_missing_grandparent_refused(self):
        self.refused(os.path.join(self.tmp, "a", "b", "c.sock"), contains="does not exist")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a")))

    def test_regular_file_at_path(self):
        write(self.path, "keep me")
        self.refused(contains="exists and is a regular file")
        with open(self.path) as f:
            self.assertEqual(f.read(), "keep me")

    def test_symlink_at_path(self):
        target = os.path.join(self.tmp, "target")
        write(target, "x")
        os.symlink(target, self.path)
        self.refused(contains="exists and is a symlink")
        self.assertTrue(os.path.islink(self.path))

    def test_directory_at_path(self):
        os.mkdir(self.path)
        self.refused(contains="exists and is a directory")

    def test_someone_elses_socket_at_path(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        s.close()
        with mock.patch.object(ls, "_our_uid", return_value=UID + 1), \
                mock.patch.object(ls, "check_parent"):
            self.refused(contains="a socket owned by uid %d" % UID)
        self.assertTrue(os.path.lexists(self.path))

    def test_stale_socket_of_ours_is_replaced(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        s.close()                                 # file left behind, nobody listening
        old = os.lstat(self.path).st_ino
        srv = self.make()
        self.assertTrue(any("removed stale socket" in m for m in self.logs), self.logs)
        st = os.lstat(self.path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        srv.server_close()
        self.assertFalse(os.path.lexists(self.path))
        del old

    def test_live_socket_refused(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        s.bind(self.path)
        s.listen(1)
        self.refused(contains="something is listening")
        self.assertTrue(os.path.lexists(self.path))

    def test_long_path_refused(self):
        p = os.path.join(self.dir, "x" * 120)
        self.refused(p)

    def test_unsupported_platform_refused(self):
        with mock.patch.object(ls.sys, "platform", "win32"):
            self.refused(contains="no peer-credential check")
        self.assertFalse(os.path.lexists(self.path))

    def test_close_leaves_a_replaced_file(self):
        srv = self.make()
        os.unlink(self.path)
        write(self.path, "someone else's")
        srv.server_close()
        with open(self.path) as f:
            self.assertEqual(f.read(), "someone else's")
        self.assertTrue(any("no longer our socket" in m for m in self.logs))

    def test_no_path(self):
        with self.assertRaises(ls.LocalSocketError):
            ls.make_local_server(self.app)        # config has no local_socket_path


# ---------------------------------------------------------------- requests over the socket
class LocalServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = short_tmp(self)
        self.config = make_config(self.tmp)
        save_devices(self.config.devices_path, [Device("Mac", MAC)], SELF)
        self.whois = StubWhois()
        self.app = BridgeApp(self.config, whois=self.whois)
        self.path = os.path.join(self.tmp, "s", "b.sock")
        self.srv = start_local(self, self.app, self.path)

    def audit(self):
        return read_audit(self.config.audit_dir)

    def test_health_and_whoami(self):
        status, body = unix_request(self.path, "GET", "/health")
        self.assertEqual((status, body["ok"]), (200, True))
        status, body = unix_request(self.path, "GET", "/v1/whoami")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"device": "local", "node": "local:uid:%d" % UID, "role": "device",
                                "server_id": "linux"})
        self.assertEqual(self.whois.calls, [])                # no vpn whois on this listener
        line = self.audit()[-1]
        self.assertEqual((line["peer"], line["uid"], line["device"], line["status"], line["node"]),
                         ("local", UID, "local", 200, "local:uid:%d" % UID))

    def test_wrong_uid_refused_and_audited(self):
        with mock.patch.object(ls, "peer_uid", return_value=UID + 1):
            self.assertEqual(unix_request(self.path, "GET", "/v1/whoami"), (403, {"error": "forbidden"}))
            self.assertEqual(unix_request(self.path, "GET", "/health"), (403, {"error": "forbidden"}))
        line = self.audit()[-1]
        self.assertEqual((line["peer"], line["uid"], line["status"], line["reason"]),
                         ("local", UID + 1, 403, "local: wrong uid %d" % (UID + 1)))
        self.assertIsNone(line["device"])
        self.assertIn("local", self.app.refusals._peers)

    def test_peer_cred_error_refused(self):
        with mock.patch.object(ls, "peer_uid", side_effect=ls.PeerCredError("xucred: short buffer")):
            self.assertEqual(unix_request(self.path, "GET", "/v1/whoami"), (403, {"error": "forbidden"}))
        with mock.patch.object(ls, "peer_uid", side_effect=RuntimeError("odd")):
            self.assertEqual(unix_request(self.path, "GET", "/v1/whoami"), (403, {"error": "forbidden"}))
        lines = self.audit()
        self.assertEqual(lines[-2]["reason"],
                         "local: peer credentials unavailable: xucred: short buffer")
        self.assertEqual(lines[-1]["reason"], "local: peer credentials unavailable: RuntimeError")
        self.assertIsNone(lines[-1]["uid"])
        self.assertEqual(lines[-1]["peer"], "local")

    def test_refusals_rate_summarised_on_local(self):
        self.app.refusals.per_window = 2
        with mock.patch.object(ls, "peer_uid", return_value=UID + 1):
            for _ in range(4):
                self.assertEqual(unix_request(self.path, "GET", "/v1/whoami")[0], 403)
        refused = [l for l in self.audit() if l.get("status") == 403]
        self.assertEqual(len(refused), 2)
        self.assertEqual(self.app.refusals._peers["local"][2], 2)     # two counted, not written

    def test_host_rule(self):
        for host in ("evil.example", "localhost:8765", "127.0.0.1", "100.100.100.1", "localhostx", ""):
            with self.subTest(host=host):
                self.assertEqual(unix_request(self.path, "GET", "/v1/whoami", host=host),
                                 (403, {"error": "forbidden"}))
        self.assertEqual(unix_request(self.path, "GET", "/v1/whoami", host=None)[0], 403)
        line = self.audit()[-1]
        self.assertEqual((line["code"], line["peer"]), ("host_not_allowed", "local"))
        self.assertEqual(unix_request(self.path, "GET", "/v1/whoami", host="LOCALHOST")[0], 200)

    def test_browser_guard(self):
        for h in ({"Origin": "http://localhost"}, {"Sec-Fetch-Site": "same-origin"}):
            with self.subTest(h=h):
                self.assertEqual(unix_request(self.path, "GET", "/v1/whoami", headers=h)[0], 403)
        self.assertEqual(self.audit()[-1]["code"], "browser_origin")

    def test_vpn_listener_unchanged_alongside(self):
        tcp = make_server(self.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        th = threading.Thread(target=tcp.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        self.addCleanup(lambda: (tcp.shutdown(), th.join(5), tcp.server_close()))
        conn = http.client.HTTPConnection("127.0.0.1", tcp.server_address[1], timeout=10)
        conn.request("GET", "/v1/whoami")
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        self.assertEqual((resp.status, body["device"], body["node"]), (200, "Mac", MAC))
        self.assertEqual(len(self.whois.calls), 1)
        # Host "localhost" is still refused on the vpn listener
        conn = http.client.HTTPConnection("127.0.0.1", tcp.server_address[1], timeout=10)
        conn.request("GET", "/v1/whoami", headers={"Host": "localhost"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()


# ---------------------------------------------------------------- read-only / read-write
class RuntimeCase(unittest.TestCase):
    read_only = True

    def setUp(self):
        self.tmp = short_tmp(self)
        t = self.tmp
        self.fake = InputFakeHerdr(make_snapshot(), screens={"w2:p1": PERM, "w1:p2": IDLE})
        self.addCleanup(self.fake.kill)
        self.config = make_config(
            t, state_dir=os.path.join(t, "state"), agents_root=os.path.join(t, "agents"),
            departments_path=os.path.join(t, "config", "departments.json"),
            notify_path=os.path.join(t, "config", "notify.json"),
            herdr_socket=self.fake.path, herdr_bin=os.path.join(t, "no-herdr"),
            transcripts_root=os.path.join(t, "transcripts"), repos=[], read_only=self.read_only)
        save_devices(self.config.devices_path, [Device("Mac", MAC), Device("iPhone", IPHONE)], SELF)
        write(self.config.departments_path, json.dumps(DEPT_JSON))
        self.whois = StubWhois()
        self.rt = app_mod.Runtime(
            self.config, whois=self.whois, client=HerdrClient(self.fake.path, timeout=2),
            notifier=FakeNotifier(), clock=Clock(), jobs_source=lambda: ([], None),
            load_probe=lambda: None, tick_s=3600, stream=False, control_push_async=False)
        self.rt.prime()
        self.tcp = make_server(self.rt.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        th = threading.Thread(target=self.tcp.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        self.path = os.path.join(t, "s", "b.sock")
        self.local = ls.make_local_server(self.rt.app, self.path, log=lambda msg: None)
        lth = threading.Thread(target=self.local.serve_forever, kwargs={"poll_interval": 0.05},
                               daemon=True)
        lth.start()

        def stop():
            self.local.shutdown()
            lth.join(5)
            self.local.server_close()
            self.tcp.shutdown()
            self.rt.stop()
            self.tcp.server_close()
            th.join(5)
        self.addCleanup(stop)

    def tcp_post(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.tcp.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=json.dumps(body), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def sock_post(self, path, body, **kw):
        return unix_request(self.path, "POST", path, body, **kw)


class ReadOnlyTests(RuntimeCase):
    read_only = True

    def test_write_routes_404_over_socket(self):
        for p, b in (("/v1/input/text", {"terminal_id": "term_aaa2", "text": "hi"}),
                     ("/v1/approve", {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH}),
                     ("/v1/confirm", {"id": "A" * 32, "hash": "0" * 64})):
            with self.subTest(p=p):
                self.assertEqual(self.sock_post(p, b)[0], 404)
        self.assertEqual(unix_request(self.path, "GET", "/v1/pending")[0], 404)
        status, state = unix_request(self.path, "GET", "/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.inputs(), [])


class ReadWriteTests(RuntimeCase):
    read_only = False

    def approve(self, post):
        status, body = post("/v1/approve", {"terminal_id": "term_bbb1", "option": "1",
                                            "prompt_hash": PERM_HASH})
        self.assertEqual(status, 202, body)
        return body["pending"]

    def test_confirm_only_from_the_same_local_caller(self):
        p = self.approve(self.sock_post)
        # a vpn device can't confirm the local caller's pending
        status, body = self.tcp_post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual((status, body["code"]), (404, "no_such_pending"))
        self.assertEqual(self.fake.inputs(), [])
        status, body = self.sock_post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_keys", {"pane_id": "w2:p1", "keys": ["1"]})])
        lines = [l for l in read_audit(self.config.audit_dir)
                 if l.get("event") == "control" and l.get("pending_id") == p["id"]]
        sent = [l for l in lines if l.get("result") == "sent"]
        self.assertEqual(len(sent), 1, lines)
        self.assertEqual((sent[0]["device"], sent[0]["node"]), ("local", "local:uid:%d" % UID))
        self.assertTrue(any(l["device"] == "Mac" for l in lines))       # the refused attempt

    def test_vpn_pending_not_confirmable_over_socket(self):
        p = self.approve(self.tcp_post)
        status, body = self.sock_post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual((status, body["code"]), (404, "no_such_pending"))
        status, body = self.tcp_post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)

    def test_origin_on_write_refused(self):
        status, body = self.sock_post("/v1/input/text", {"terminal_id": "term_aaa2", "text": "hi"},
                                      headers={"Origin": "http://localhost"})
        self.assertEqual((status, body), (403, {"error": "forbidden"}))
        self.assertEqual(self.fake.inputs(), [])

    def test_wrong_uid_cannot_write(self):
        with mock.patch.object(ls, "peer_uid", return_value=UID + 1):
            status, _ = self.sock_post("/v1/input/text", {"terminal_id": "term_aaa2", "text": "hi"})
        self.assertEqual(status, 403)
        self.assertEqual(self.fake.inputs(), [])


# ---------------------------------------------------------------- the stream
class StreamOverSocketTests(ServerStreamBase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(short_tmp(self), "s", "b.sock")
        self.local = start_local(self, self.app, self.path)

    def test_open_snapshot_close(self):
        c, status = unix_ws_connect(self.path)
        self.assertEqual(status, 101)
        self.clients.append(c)
        snap = c.recv_json(type="snapshot")
        self.assertIsNotNone(snap)
        self.assertIs(snap["read_only"], True)
        time.sleep(0.5)                       # past recheck_s (0.2): still allowed
        c.send_json({"op": "ping", "id": 7})
        self.assertEqual(c.recv_json(type="pong")["id"], 7)
        c.send_frame(w.OP_CLOSE, struct.pack("!H", 1000))
        c.close()
        end = time.monotonic() + 5
        while self.hub.session_count() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.hub.session_count(), 0)
        up = [l for l in self.audit_lines() if l.get("event") == "stream.upgrade"]
        self.assertEqual((up[-1]["peer"], up[-1]["device"], up[-1]["uid"]), ("local", "local", UID))
        self.assertEqual(self.whois.calls, [])

    def test_origin_refused(self):
        c, status = unix_ws_connect(self.path, headers={"Origin": "http://localhost"})
        self.assertIsNone(c)
        self.assertEqual(status, 403)
        self.assertEqual(self.hub.session_count(), 0)

    def test_wrong_uid_refused(self):
        with mock.patch.object(ls, "peer_uid", return_value=UID + 1):
            c, status = unix_ws_connect(self.path)
        self.assertIsNone(c)
        self.assertEqual(status, 403)


# ---------------------------------------------------------------- serve
class ServeTests(unittest.TestCase):
    def run_serve(self, local_socket=None, check=None):
        tmp = short_tmp(self)
        fh = FakeHerdr({"version": "0.9.5", "protocol": 22, "workspaces": [], "tabs": [], "panes": [],
                        "layouts": [], "agents": []})
        self.addCleanup(fh.kill)
        over = {}
        if local_socket is not None:
            over["local_socket"] = local_socket(tmp)
        config = make_config(tmp, state_dir=os.path.join(tmp, "state"), agents_root=os.path.join(tmp, "agents"),
                             departments_path=os.path.join(tmp, "d.json"), notify_path=os.path.join(tmp, "n.json"),
                             herdr_socket=fh.path, transcripts_root=os.path.join(tmp, "t"), **over)
        listening = threading.Event()
        seen = {}

        class Out(io.StringIO):
            def write(self, s):
                r = super().write(s)
                if "listening" in s:
                    listening.set()
                return r
        out = Out()
        made = []

        def make_local(app, log=None):
            srv = ls.make_local_server(app, log=log)
            made.append(srv)
            return srv

        def poke():
            listening.wait(10)
            if check:
                seen.update(check(config))
            signal.raise_signal(signal.SIGTERM)
        threading.Thread(target=poke, daemon=True).start()
        code = app_mod.run_serve(
            config, out, runtime_factory=lambda cfg: app_mod.Runtime(
                cfg, whois=StubWhois(), client=HerdrClient(fh.path), tick_s=3600),
            make_server_fn=lambda a: make_server(a, host="127.0.0.1", port=0, allow_loopback_for_tests=True),
            make_local_server_fn=make_local)
        return code, out.getvalue(), made, seen, config

    def test_off_by_default(self):
        code, out, made, _, _ = self.run_serve()
        self.assertEqual(code, 0)
        first = out.splitlines()[0]
        self.assertIn("listening on http://127.0.0.1:", first)
        self.assertTrue(first.endswith("local socket: off"), first)
        self.assertEqual(made, [])

    def test_enabled_serves_and_cleans_up(self):
        def check(config):
            p = config.local_socket_path
            return {"exists": os.path.exists(p), "whoami": unix_request(p, "GET", "/v1/whoami")}
        code, out, made, seen, config = self.run_serve(
            local_socket=lambda tmp: {"enabled": True, "path": os.path.join(tmp, "s", "b.sock")},
            check=check)
        self.assertEqual(code, 0)
        first = out.splitlines()[0]
        self.assertTrue(first.endswith("local socket: %s" % config.local_socket_path), first)
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["whoami"][0], 200)
        self.assertEqual(seen["whoami"][1]["device"], "local")
        self.assertFalse(os.path.lexists(config.local_socket_path))    # removed on shutdown

    def test_unsafe_folder_stops_the_start(self):
        tmp = short_tmp(self)
        d = os.path.join(tmp, "open")
        os.mkdir(d)
        os.chmod(d, 0o755)
        config = make_config(tmp, local_socket={"enabled": True, "path": os.path.join(d, "b.sock")})
        closed = []

        class FakeSrv:
            def server_close(self):
                closed.append(True)
        err = io.StringIO()
        with redirect_stderr(err):
            code = app_mod.run_serve(config, io.StringIO(),
                                     runtime_factory=lambda cfg: type("R", (), {"app": BridgeApp(
                                         cfg, whois=StubWhois())})(),
                                     make_server_fn=lambda a: FakeSrv())
        self.assertEqual(code, 1)
        self.assertIn("group or other permissions", err.getvalue())
        self.assertEqual(closed, [True])
        self.assertFalse(os.path.lexists(os.path.join(d, "b.sock")))


if __name__ == "__main__":
    unittest.main()
