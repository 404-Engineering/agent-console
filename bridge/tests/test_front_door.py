"""FX1: the HTTP front door (SR1 F1, F3, F4). Loopback 127.0.0.1 port 0, fake whois, fake herdr.

SR1's proof tests for F1, F3 and F4 are kept here inverted: each now shows the weakness is gone.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

from console_bridge import server as server_mod
from console_bridge.config import ConfigError, parse_config
from console_bridge.server import (RefusalLimiter, host_allowed, make_server,
                                   parse_host_header)

from tests.test_control_routes import RoutesCase
from tests.test_server import MAC, OWNER, PEER, SELF, ServerTestCase, make_config


def raw_request(port, data, timeout=5.0):
    """Send raw bytes, return the whole reply (b"" when the server just closed)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        s.sendall(data)
        out = b""
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            out += chunk
        return out
    finally:
        s.close()


def status_of(reply):
    return int(reply.split(b" ", 2)[1]) if reply.startswith(b"HTTP/") else None


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---------------------------------------------------------------- F1 units
class HostParsingTests(unittest.TestCase):
    NAMES = frozenset({"100.100.100.1", "127.0.0.1", "server1.example.ts.net", "fd7a:115c:a1e0::5"})
    PORTS = frozenset({8765})

    def test_parse(self):
        self.assertEqual(parse_host_header("Server1.Example.ts.net."), ("server1.example.ts.net", None))
        self.assertEqual(parse_host_header("100.100.100.1:8765"), ("100.100.100.1", 8765))
        self.assertEqual(parse_host_header("[FD7A:115C:A1E0::5]:8765"), ("fd7a:115c:a1e0::5", 8765))
        self.assertEqual(parse_host_header("[fd7a:115c:a1e0::5]"), ("fd7a:115c:a1e0::5", None))
        for bad in ("", " ", "a b", "fd7a::5", "[fd7a::5", "[1.2.3.4]:1", "host:", "host:0",
                    "host:99999", "host:+80", "user@host", "host/x", "[::1]x", "h\x00", "é.example",
                    "x" * 300, None, 5):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_host_header(bad))

    def test_allowed(self):
        ok = ("100.100.100.1:8765", "100.100.100.1", "SERVER1.example.ts.net:8765",
              "server1.example.ts.net.", "[fd7a:115c:a1e0::5]:8765", "127.0.0.1:8765")
        for h in ok:
            with self.subTest(h=h):
                self.assertTrue(host_allowed(h, self.NAMES, self.PORTS))
        bad = ("attacker.example.com:8765", "attacker.example.com", "100.100.100.1:8443",
               "server1.example.ts.net.attacker.example", "100.100.100.2:8765",
               "server1:8765", "localhost:8765")
        for h in bad:
            with self.subTest(h=h):
                self.assertFalse(host_allowed(h, self.NAMES, self.PORTS))


class HostNamesConfigTests(unittest.TestCase):
    def cfg(self, names):
        return make_config("/tmp/fx1-not-used", host_names=names)

    def test_valid_names_normalised(self):
        c = self.cfg(["Server1.Example.ts.net.", "server1.example.ts.net", "100.100.100.7"])
        self.assertEqual(c.host_names, ("server1.example.ts.net", "100.100.100.7"))
        self.assertEqual(make_config("/tmp/fx1-not-used").host_names, ())

    def test_invalid_names_refused(self):
        for bad in ("*.example.ts.net", "linux:8765", "localhost", "a.localhost", "192.168.1.5",
                    "8.8.8.8", "has space.example", "", "-bad.example", "a..b", "x" * 254,
                    "1.2.3", 5, None, "http://linux.example"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    self.cfg([bad])
        with self.assertRaises(ConfigError):
            self.cfg("linux.example.ts.net")          # not a list
        with self.assertRaises(ConfigError):
            self.cfg(["n%d.example" % i for i in range(17)])

    def test_example_config_has_host_names(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "examples", "bridge.example.json")) as f:
            data = json.load(f)
        self.assertIn("host_names", data)
        self.assertTrue(parse_config(data).host_names)


# ---------------------------------------------------------------- F1 over HTTP
class FrontDoorTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp.name, host_names=["server1.example.ts.net"])
        self.app.config = self.config
        self.srv.allowed_host_names = self.srv.allowed_host_names | {"server1.example.ts.net"}

    def get(self, path, headers):
        return self.request("GET", path, headers=headers)[:2]

    def test_own_names_accepted(self):
        for host in ("127.0.0.1:%d" % self.port, "127.0.0.1", "100.100.100.1:8765",
                     "server1.example.ts.net:%d" % self.port, "SERVER1.example.ts.net"):
            with self.subTest(host=host):
                self.assertEqual(self.get("/v1/whoami", {"Host": host})[0], 200)

    def test_foreign_host_refused_before_whois(self):
        for host in ("attacker.example.com:%d" % self.port, "attacker.example.com",
                     "127.0.0.1:1", "100.100.100.2:8765"):
            with self.subTest(host=host):
                self.whois.calls.clear()
                self.assertEqual(self.get("/v1/whoami", {"Host": host}), (403, {"error": "forbidden"}))
                self.assertEqual(self.get("/health", {"Host": host}), (403, {"error": "forbidden"}))
                self.assertEqual(self.whois.calls, [])
        line = self.audit_lines()[-1]
        self.assertEqual((line["event"], line["code"], line["status"]),
                         ("request.refused", "host_not_allowed", 403))
        self.assertEqual(line["host"], "100.100.100.2:8765")

    def test_missing_or_repeated_host_refused(self):
        reply = raw_request(self.port, b"GET /health HTTP/1.0\r\n\r\n")
        self.assertEqual(status_of(reply), 403)
        reply = raw_request(self.port, b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                       b"Host: attacker.example\r\n\r\n")
        self.assertEqual(status_of(reply), 403)
        reasons = [l["reason"] for l in self.audit_lines()[-2:]]
        self.assertEqual(reasons, ["host header missing", "host header repeated"])

    def test_browser_headers_refused_on_every_v1_path(self):
        for header, value in (("Origin", "https://evil.example"), ("Origin", "null"),
                              ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Mode", "cors"),
                              ("Sec-Fetch-Dest", "empty"), ("Sec-Fetch-User", "?1")):
            for path in ("/v1/whoami", "/v1/state", "/v1/nope", STREAM):
                with self.subTest(header=header, path=path):
                    self.whois.calls.clear()
                    self.assertEqual(self.get(path, {header: value}), (403, {"error": "forbidden"}))
                    self.assertEqual(self.whois.calls, [])
        line = self.audit_lines()[-1]
        self.assertEqual((line["event"], line["code"]), ("request.refused", "browser_origin"))
        self.assertIn("Sec-Fetch-User", line["reason"])

    def test_health_ignores_browser_headers_but_not_host(self):
        self.assertEqual(self.get("/health", {"Origin": "https://x.example"})[0], 200)
        self.assertEqual(self.get("/health", {"Origin": "https://x.example",
                                              "Host": "x.example"})[0], 403)

    def test_websocket_upgrade_with_browser_header_refused(self):
        req = ("GET /v1/stream HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
               "Sec-WebSocket-Version: 13\r\nSec-Fetch-Site: same-origin\r\n\r\n" % self.port)
        self.app.stream = mock.Mock(accepting=True)
        reply = raw_request(self.port, req.encode())
        self.assertEqual(status_of(reply), 403)
        self.app.stream.serve.assert_not_called()


STREAM = "/v1/stream"


class SR1ProofF1Inverted(RoutesCase):
    """SR1 test_f1_reads_accept_foreign_host_without_origin, inverted."""

    def test_f1_reads_refuse_foreign_host(self):
        h = {"Host": "attacker.example.com:8443"}
        for path in ("/v1/state", "/v1/waiting", "/v1/audit", "/v1/audit/export?format=json",
                     "/v1/search?q=hello", "/v1/transcripts/abc", "/v1/journal",
                     "/v1/pending", "/v1/whoami"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, headers=h), (403, {"error": "forbidden"}))
        # the same reads from the app (its own Host, no browser headers) still work
        self.assertEqual(self.request("GET", "/v1/state")[0], 200)

    def test_same_origin_browser_get_refused(self):
        # A rebound page that somehow sent a good Host still carries Sec-Fetch-Site
        h = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
        self.assertEqual(self.request("GET", "/v1/state", headers=h), (403, {"error": "forbidden"}))


# ---------------------------------------------------------------- F3
class SR1ProofF3Inverted(RoutesCase):
    def audit_bytes(self):
        d = self.config.audit_dir
        if not os.path.isdir(d):
            return 0
        return sum(os.path.getsize(os.path.join(d, n)) for n in os.listdir(d))

    def test_f3_refused_lines_are_short(self):
        """SR1 test_f3_refused_requests_each_write_a_long_audit_line, inverted."""
        self.as_node("nSTRANGER1CNTRL", "someone@example.com")
        before = self.audit_bytes()
        path = "/" + "a" * 2040
        for _ in range(50):
            self.assertEqual(self.request("GET", path)[0], 403)
        per_line = (self.audit_bytes() - before) / 50
        self.assertLess(per_line, 700, per_line)
        line = self.audit_lines()[-1]
        self.assertLessEqual(len(line["path"]), server_mod.AUDIT_FIELD_MAX + 3)

    def test_foreign_host_and_headers_capped(self):
        self.request("GET", "/" + "b" * 2000, headers={"Host": "h" * 250 + ".example",
                                                       "Origin": "o" * 3000})
        line = self.audit_lines()[-1]
        self.assertEqual(line["code"], "host_not_allowed")
        self.assertLess(len(json.dumps(line)), 700)

    def test_refusals_rate_limited_per_peer_then_summarised(self):
        clock = Clock()
        self.rt.app.refusals = RefusalLimiter(per_window=5, window=60.0, clock=clock)
        self.as_node("nSTRANGER1CNTRL", "someone@example.com")
        for _ in range(12):
            self.assertEqual(self.request("GET", "/v1/state")[0], 403)
        refused = [l for l in self.audit_lines() if l.get("status") == 403]
        self.assertEqual(len(refused), 5)
        # allowed callers are never throttled
        self.as_node(MAC)
        for _ in range(8):
            self.assertEqual(self.request("GET", "/v1/whoami")[0], 200)
        self.assertEqual(len([l for l in self.audit_lines() if l.get("path") == "/v1/whoami"]), 8)
        clock.t += 61
        self.rt.app.flush_refusal_summaries()
        summary = [l for l in self.audit_lines() if l.get("event") == "refused.summary"]
        self.assertEqual(len(summary), 1)
        self.assertEqual((summary[0]["peer"], summary[0]["suppressed"]), ("127.0.0.1", 7))
        self.assertEqual(summary[0]["server_id"], "linux")
        # a new window writes again
        self.as_node("nSTRANGER1CNTRL", "someone@example.com")
        self.request("GET", "/v1/state")
        self.assertEqual(self.audit_lines()[-1]["status"], 403)

    def test_summary_written_by_the_poll_loop(self):
        clock = Clock()
        self.rt.app.refusals = RefusalLimiter(per_window=1, window=60.0, clock=clock)
        self.request("GET", "/v1/state", headers={"Origin": "https://x"})
        self.request("GET", "/v1/state", headers={"Origin": "https://x"})
        clock.t += 61
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if any(l.get("event") == "refused.summary" for l in self.audit_lines()):
                break
            time.sleep(0.05)
        self.assertTrue(any(l.get("event") == "refused.summary" for l in self.audit_lines()))


class RefusalLimiterTests(unittest.TestCase):
    def test_window_and_counts(self):
        c = Clock()
        lim = RefusalLimiter(per_window=2, window=60.0, clock=c)
        self.assertEqual([lim.admit("a") for _ in range(4)], [True, True, False, False])
        self.assertTrue(lim.admit("b"))
        lim.note_connection("a")
        self.assertEqual(lim.due(), [])
        c.t += 60
        out = lim.due()
        self.assertEqual([(r["peer"], r["suppressed"], r["connections_refused"]) for r in out],
                         [("a", 2, 1)])        # b had nothing suppressed: no line
        self.assertEqual(lim.due(), [])
        self.assertTrue(lim.admit("a"))

    def test_quiet_old_window_restarts(self):
        c = Clock()
        lim = RefusalLimiter(per_window=1, window=60.0, clock=c)
        self.assertTrue(lim.admit("a"))
        c.t += 61
        self.assertTrue(lim.admit("a"))       # no summary pending: fresh window at once

    def test_peer_table_is_bounded(self):
        c = Clock()
        lim = RefusalLimiter(per_window=1, window=60.0, max_peers=3, clock=c)
        for i in range(10):
            lim.admit("10.0.0.%d" % i)
            lim.admit("10.0.0.%d" % i)
        self.assertLessEqual(len(lim._peers), 4)
        c.t += 60
        peers = {r["peer"]: r["suppressed"] for r in lim.due()}
        self.assertIn("*", peers)
        # 3 tracked peers suppress 1 each; the shared bucket writes 1 of its 14 and counts 13
        self.assertEqual(peers["*"], 13)
        self.assertEqual(sum(peers.values()), 16)


# ---------------------------------------------------------------- F4
class ConnectionCapTests(ServerTestCase):
    def open_partial(self, n):
        socks = []
        for _ in range(n):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            s.sendall(b"GET /v1/whoami HTTP/1.1\r\nX-a: ")
            socks.append(s)
            self.addCleanup(s.close)
        return socks

    def wait_counts(self, total, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.srv.connection_counts()[0] == total:
                return True
            time.sleep(0.02)
        return self.srv.connection_counts()[0] == total

    def closed_by_server(self, s, timeout=2.0):
        s.settimeout(timeout)
        try:
            return s.recv(1) == b""
        except ConnectionResetError:
            return True
        except socket.timeout:
            return False

    def test_f4_partial_headers_hold_at_most_the_per_ip_cap(self):
        """SR1 test_f4_partial_headers_hold_threads, inverted: 60 slow clients hold <= 16."""
        base = threading.active_count()
        socks = self.open_partial(60)
        time.sleep(0.5)
        held = threading.active_count() - base
        self.assertLessEqual(held, server_mod.MAX_CONNECTIONS_PER_IP + 1, held)
        self.assertEqual(self.srv.connection_counts()[0], server_mod.MAX_CONNECTIONS_PER_IP)
        for s in socks:
            s.close()
        self.assertTrue(self.wait_counts(0, timeout=5))
        self.assertEqual(self.request("GET", "/v1/whoami")[0], 200)

    def test_per_ip_cap_refuses_extras_without_a_thread(self):
        self.srv.max_connections_per_ip = 3
        socks = self.open_partial(3)
        self.assertTrue(self.wait_counts(3))
        extra = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(extra.close)
        self.assertTrue(self.closed_by_server(extra))
        self.whois.calls.clear()
        socks[0].close()
        self.assertTrue(self.wait_counts(2))
        self.assertEqual(self.request("GET", "/v1/whoami")[0], 200)
        self.assertEqual(self.app.refusals._peers["127.0.0.1"][3], 1)

    def test_total_cap(self):
        self.srv.max_connections = 2
        self.open_partial(2)
        self.assertTrue(self.wait_counts(2))
        extra = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(extra.close)
        self.assertTrue(self.closed_by_server(extra))

    def test_head_deadline_drops_a_drip_feeding_client(self):
        with mock.patch.object(server_mod.BridgeHandler, "head_timeout", 0.6):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(b"GET /v1/whoami HTTP/1.1\r\n")
            start = time.monotonic()
            closed = False
            while time.monotonic() - start < 4:
                try:
                    s.sendall(b"X-a: b\r\n")         # one header line every 0.1 s
                except OSError:
                    closed = True
                    break
                s.settimeout(0.1)
                try:
                    if s.recv(1) == b"":
                        closed = True
                        break
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
                    break
            self.assertTrue(closed)
            self.assertLess(time.monotonic() - start, 3.0)
        self.assertTrue(self.wait_counts(0))

    def test_body_deadline(self):
        self.app.router.add("POST", "/v1/echo", lambda ctx: (200, {"body": ctx.body}))
        with mock.patch.object(server_mod.BridgeHandler, "body_timeout", 0.5):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(b"POST /v1/echo HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json"
                      b"\r\nContent-Length: 100\r\n\r\n{")
            s.settimeout(5)
            reply = b""
            start = time.monotonic()
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                reply += chunk
            self.assertEqual(status_of(reply), 408)
            self.assertLess(time.monotonic() - start, 3.0)

    def test_normal_requests_unaffected(self):
        for _ in range(30):
            self.assertEqual(self.request("GET", "/v1/whoami")[0], 200)
        self.assertTrue(self.wait_counts(0))


class PeerRangeTests(unittest.TestCase):
    def test_only_vpn_peers_admitted(self):
        srv = server_mod.BridgeHTTPServer.__new__(server_mod.BridgeHTTPServer)
        srv.allow_loopback_peers = False
        for ip, ok in (("100.64.0.5", True), ("100.127.255.1", True), ("fd7a:115c:a1e0::9", True),
                       ("::ffff:100.64.0.5", True), ("127.0.0.1", False), ("::1", False),
                       ("192.168.1.10", False), ("8.8.8.8", False), ("fe80::1%eth0", False),
                       ("junk", False)):
            with self.subTest(ip=ip):
                self.assertEqual(srv._peer_in_range(ip), ok)
        srv.allow_loopback_peers = True
        self.assertTrue(srv._peer_in_range("127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
