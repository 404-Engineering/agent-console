import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler

from console_bridge.whois import Identity, WhoisClient, WhoisError, format_addr, parse_whois


def whois_answer(login="user@example.com", stable="nMAC1CNTRL",
                 name="example-mac.vpn-example.ts.net.", tags=None):
    """A LocalAPI whois answer shaped like the real one (placeholder values)."""
    node = {"ID": 123, "StableID": stable, "Name": name, "Addresses": ["100.100.100.2/32"]}
    if tags is not None:
        node["Tags"] = tags
    return {"Node": node,
            "UserProfile": {"ID": 456, "LoginName": login, "DisplayName": "Example"},
            "CapMap": {}}


class FakeLocalAPI:
    """A fake tailscaled LocalAPI on a Unix socket in a temp folder.

    `answers` maps peer IP -> dict (200 JSON), int (that HTTP status), "hang" or "garbage".
    """

    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.requests = []   # (path, query addr, Host header)
        self._tmp = tempfile.TemporaryDirectory()
        self.socket_path = os.path.join(self._tmp.name, "tailscaled.sock")
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                addr = urllib.parse.parse_qs(u.query).get("addr", [""])[0]
                fake.requests.append((u.path, addr, self.headers.get("Host")))
                if u.path != "/localapi/v0/whois" or self.headers.get("Host") != "local-tailscaled.sock":
                    return self._send(403, b"forbidden")
                if addr.startswith("["):
                    ip = addr[1:addr.index("]")]
                elif addr.count(":") == 1:
                    ip = addr.split(":")[0]
                else:
                    ip = addr
                ans = fake.answers.get(ip)
                if ans is None:
                    return self._send(404, b"no match for IP:port")
                if ans == "hang":
                    time.sleep(3)
                    return self._send(200, b"{}")
                if ans == "garbage":
                    return self._send(200, b"<html>")
                if isinstance(ans, int):
                    return self._send(ans, b"error")
                return self._send(200, json.dumps(ans).encode())

            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
            block_on_close = False

        self.server = Server(self.socket_path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class ParseTests(unittest.TestCase):
    def test_parse(self):
        ident = parse_whois(whois_answer())
        self.assertEqual(ident, Identity("user@example.com", "nMAC1CNTRL",
                                         "example-mac.vpn-example.ts.net", ()))

    def test_tags(self):
        ident = parse_whois(whois_answer(login="tagged-devices", tags=["tag:monitor"]))
        self.assertEqual(ident.tags, ("tag:monitor",))
        self.assertEqual(parse_whois(whois_answer(tags=None)).tags, ())

    def test_missing_fields_fail(self):
        good = whois_answer()
        cases = []
        for path in [("Node",), ("UserProfile",), ("Node", "StableID"), ("Node", "Name"),
                     ("UserProfile", "LoginName")]:
            d = json.loads(json.dumps(good))
            parent = d
            for p in path[:-1]:
                parent = parent[p]
            del parent[path[-1]]
            cases.append(d)
        d = whois_answer()
        d["Node"]["StableID"] = ""
        cases.append(d)
        cases.append(whois_answer(tags="tag:x"))
        cases.append([])
        for d in cases:
            with self.subTest(d=d), self.assertRaises(WhoisError):
                parse_whois(d)

    def test_format_addr(self):
        self.assertEqual(format_addr("100.1.2.3", 41641), "100.1.2.3:41641")
        self.assertEqual(format_addr("fd7a:115c:a1e0::5", 80), "[fd7a:115c:a1e0::5]:80")
        self.assertEqual(format_addr("100.1.2.3"), "100.1.2.3")
        with self.assertRaises(ValueError):
            format_addr("not-an-ip", 1)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeLocalAPI({
            "100.100.100.2": whois_answer(),
            "100.100.100.3": whois_answer(login="tagged-devices", stable="nTP1CNTRL",
                                          tags=["tag:monitor"]),
            "100.100.100.4": {"Node": {"StableID": "nX1CNTRL"}},
            "100.100.100.5": "hang",
            "100.100.100.6": "garbage",
            "100.100.100.7": 500,
        })
        self.addCleanup(self.api.close)
        self.clock = FakeClock()
        self.client = WhoisClient(self.api.socket_path, timeout=0.5, cache_ttl=30, clock=self.clock)

    def test_lookup(self):
        ident = self.client.lookup("100.100.100.2", 50000)
        self.assertEqual(ident.node, "nMAC1CNTRL")
        path, addr, host = self.api.requests[0]
        self.assertEqual((path, addr, host),
                         ("/localapi/v0/whois", "100.100.100.2:50000", "local-tailscaled.sock"))

    def test_tagged_node_returned_with_tags(self):
        self.assertEqual(self.client.lookup("100.100.100.3", 1).tags, ("tag:monitor",))

    def test_failures_fail_closed(self):
        for ip in ["100.100.100.4", "100.100.100.6", "100.100.100.7", "100.100.100.99",
                   "not-an-ip"]:
            with self.subTest(ip=ip), self.assertRaises(WhoisError):
                self.client.lookup(ip, 1)

    def test_timeout(self):
        start = time.monotonic()
        with self.assertRaises(WhoisError):
            self.client.lookup("100.100.100.5", 1)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_missing_socket(self):
        c = WhoisClient(os.path.join(os.path.dirname(self.api.socket_path), "nope.sock"))
        with self.assertRaises(WhoisError):
            c.lookup("100.100.100.2", 1)

    def test_cache_and_expiry(self):
        self.client.lookup("100.100.100.2", 1)
        self.client.lookup("100.100.100.2", 2)  # same IP, other port: cached
        self.assertEqual(len(self.api.requests), 1)
        self.clock.t += 29
        self.client.lookup("100.100.100.2", 3)
        self.assertEqual(len(self.api.requests), 1)
        self.clock.t += 2  # past 30 s
        self.client.lookup("100.100.100.2", 4)
        self.assertEqual(len(self.api.requests), 2)

    def test_failures_not_cached(self):
        with self.assertRaises(WhoisError):
            self.client.lookup("100.100.100.99", 1)
        self.api.answers["100.100.100.99"] = whois_answer(stable="nNEW1CNTRL")
        self.assertEqual(self.client.lookup("100.100.100.99", 1).node, "nNEW1CNTRL")

    def test_cached_answer_changes_after_expiry(self):
        self.client.lookup("100.100.100.2", 1)
        self.api.answers["100.100.100.2"] = 404
        self.assertEqual(self.client.lookup("100.100.100.2", 1).node, "nMAC1CNTRL")
        self.clock.t += 31
        with self.assertRaises(WhoisError):
            self.client.lookup("100.100.100.2", 1)


if __name__ == "__main__":
    unittest.main()
