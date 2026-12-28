import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import errno
import http.client
import json
import os
import ssl
import stat
import tempfile
import threading
import types
import unittest
from unittest import mock

from console_bridge import server as server_mod
from console_bridge.audit import AuditLog
from console_bridge.config import ConfigError, parse_config
from console_bridge.devices import Device, DeviceList, save_devices
from console_bridge.server import (MAX_BODY, BindError, BridgeApp, make_server,
                                   make_tls_context)
from console_bridge.whois import Identity, WhoisError

OWNER = "user@example.com"
SELF = "nSELF1CNTRL"
PEER = "nPEER1CNTRL"
MAC = "nMAC1CNTRL"


class StubWhois:
    """Stands in for WhoisClient: every test client comes from 127.0.0.1."""

    def __init__(self):
        self.identity = Identity(OWNER, MAC, "mac.example.ts.net", ())
        self.error = None
        self.calls = []

    def lookup(self, ip, port=None):
        self.calls.append((ip, port))
        if self.error:
            raise self.error
        return self.identity


def make_config(tmp, **over):
    d = {"server_id": "linux", "listen_host": "100.100.100.1", "listen_port": 8765,
         "owner_login": OWNER, "self_node": SELF, "peer_nodes": [PEER],
         "devices_path": os.path.join(tmp, "config", "devices.json"),
         "audit_dir": os.path.join(tmp, "state", "audit")}
    d.update(over)
    return parse_config(d)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(self.tmp.name)
        save_devices(self.config.devices_path, [Device("Mac", MAC)], SELF)
        self.whois = StubWhois()
        self.app = BridgeApp(self.config, whois=self.whois)
        self.srv = make_server(self.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05},
                             daemon=True)
        t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data else None), resp
        finally:
            conn.close()

    def audit_lines(self):
        d = self.config.audit_dir
        out = []
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name)) as f:
                out += [json.loads(line) for line in f]
        return out


class RoutingTests(ServerTestCase):
    def test_health(self):
        status, body, resp = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "server_id": "linux", "version": server_mod.VERSION})
        self.assertEqual(resp.getheader("Content-Type"), "application/json")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_whoami(self):
        status, body, _ = self.request("GET", "/v1/whoami?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(body["device"], "Mac")
        self.assertEqual(body["node"], MAC)

    def test_whois_called_with_peer_ip_and_port(self):
        self.request("GET", "/health")
        ip, port = self.whois.calls[0]
        self.assertEqual(ip, "127.0.0.1")
        self.assertIsInstance(port, int)

    def test_unknown_path_404_only_after_auth(self):
        status, body, _ = self.request("GET", "/v1/nope")
        self.assertEqual((status, body), (404, {"error": "not found"}))
        self.whois.identity = Identity(OWNER, "nOTHER1CNTRL", "x", ())
        status, body, _ = self.request("GET", "/v1/nope")
        self.assertEqual((status, body), (403, {"error": "forbidden"}))

    def test_method_not_allowed(self):
        status, _, _ = self.request("DELETE", "/health")
        self.assertEqual(status, 405)

    def test_head(self):
        status, body, _ = self.request("HEAD", "/health")
        self.assertEqual((status, body), (200, None))

    def test_post_body_and_query(self):
        seen = {}
        def echo(ctx):
            seen.update(body=ctx.body, query=ctx.query, device=ctx.caller.device_name)
            return 200, {"ok": True}
        self.app.router.add("POST", "/v1/echo", echo)
        status, _, _ = self.request("POST", "/v1/echo?a=1&a=2&b=",
                                    body=json.dumps({"k": "v"}),
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(seen, {"body": {"k": "v"}, "query": {"a": ["1", "2"], "b": [""]},
                                "device": "Mac"})

    def test_bad_json_400(self):
        self.app.router.add("POST", "/v1/echo", lambda ctx: (200, {}))
        status, _, _ = self.request("POST", "/v1/echo", body=b"{nope")
        self.assertEqual(status, 400)

    def test_oversize_body_413(self):
        called = []
        self.app.router.add("POST", "/v1/echo", lambda ctx: called.append(1) or (200, {}))
        status, body, _ = self.request("POST", "/v1/echo", body=b"x" * (MAX_BODY + 1))
        self.assertEqual((status, body), (413, {"error": "body too large"}))
        self.assertEqual(called, [])
        # Declared size alone is enough to refuse; the body is never read.
        status, _, _ = self.request("POST", "/v1/echo", body=b"{}",
                                    headers={"Content-Length": str(10 * MAX_BODY)})
        self.assertIn(status, (413, None))

    def test_chunked_refused(self):
        self.app.router.add("POST", "/v1/echo", lambda ctx: (200, {}))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/v1/echo", body=iter([b"{}"]), encode_chunked=True,
                     headers={"Transfer-Encoding": "chunked"})
        self.assertEqual(conn.getresponse().status, 411)
        conn.close()

    def test_handler_error_500(self):
        def boom(ctx):
            raise RuntimeError("secret detail")
        self.app.router.add("GET", "/v1/boom", boom)
        status, body, _ = self.request("GET", "/v1/boom")
        self.assertEqual((status, body), (500, {"error": "internal"}))

    def test_router_rejects_duplicates(self):
        with self.assertRaises(ValueError):
            self.app.router.add("GET", "/health", lambda ctx: (200, {}))


class AuthTests(ServerTestCase):
    def assertForbidden(self, path="/v1/whoami", method="GET"):
        status, body, _ = self.request(method, path)
        self.assertEqual((status, body), (403, {"error": "forbidden"}))

    def test_tagged_refused(self):
        self.whois.identity = Identity("tagged-devices", "nTP1CNTRL", "tp", ("tag:monitor",))
        self.assertForbidden()
        self.assertForbidden("/health")
        self.assertEqual(self.audit_lines()[-1]["reason"], "tagged node")

    def test_wrong_user_refused(self):
        self.whois.identity = Identity("other@example.org", MAC, "mac", ())
        self.assertForbidden()
        self.assertEqual(self.audit_lines()[-1]["reason"], "wrong user")

    def test_unlisted_refused(self):
        self.whois.identity = Identity(OWNER, "nOTHER1CNTRL", "x", ())
        self.assertForbidden()
        self.assertEqual(self.audit_lines()[-1]["reason"], "node not listed")

    def test_self_node_refused(self):
        self.whois.identity = Identity(OWNER, SELF, "linux", ())
        self.assertForbidden("/health")
        self.assertEqual(self.audit_lines()[-1]["reason"], "self node")

    def test_whois_failure_403(self):
        self.whois.error = WhoisError("timed out")
        self.assertForbidden("/health")
        self.assertTrue(self.audit_lines()[-1]["reason"].startswith("whois failed"))
        self.whois.error = RuntimeError("unexpected")
        self.assertForbidden("/health")

    def test_peer_health_only(self):
        self.whois.identity = Identity("tagged-devices", PEER, "mac-server", ("tag:agent-server",))
        status, body, _ = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertForbidden("/v1/whoami")
        self.assertForbidden("/v1/nope")
        self.assertEqual(self.audit_lines()[-1]["reason"], "peer node: health only")

    def test_device_list_hot_reload(self):
        self.whois.identity = Identity(OWNER, "nIPAD1CNTRL", "ipad", ())
        self.assertForbidden()
        save_devices(self.config.devices_path, [Device("Mac", MAC), Device("iPad", "nIPAD1CNTRL")],
                     SELF)
        st = os.stat(self.config.devices_path)
        os.utime(self.config.devices_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        status, body, _ = self.request("GET", "/v1/whoami")
        self.assertEqual((status, body["device"]), (200, "iPad"))
        save_devices(self.config.devices_path, [Device("Mac", MAC)], SELF)
        os.utime(self.config.devices_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2 * 10**9))
        self.assertForbidden()

    def test_authorize_hook_directly(self):
        fake = types.SimpleNamespace(client_address=("127.0.0.1", 5555), command="GET",
                                     path="/v1/ws?x=1")
        out = self.app.authorize(fake)
        self.assertTrue(out.allowed)
        self.assertEqual(out.caller.device_name, "Mac")
        self.whois.error = WhoisError("x")
        out = self.app.authorize(fake)
        self.assertFalse(out.allowed)
        self.assertIsNone(out.caller)


class AuditIntegrationTests(ServerTestCase):
    def test_line_written_0600(self):
        self.request("GET", "/v1/whoami")
        lines = self.audit_lines()
        self.assertEqual(len(lines), 1)
        rec = lines[0]
        for key in ("ts", "peer", "method", "path", "user", "node", "node_name", "tags",
                    "status", "reason", "server_id", "device"):
            self.assertIn(key, rec)
        self.assertEqual((rec["path"], rec["status"], rec["reason"], rec["device"]),
                         ("/v1/whoami", 200, None, "Mac"))
        for name in os.listdir(self.config.audit_dir):
            mode = stat.S_IMODE(os.stat(os.path.join(self.config.audit_dir, name)).st_mode)
            self.assertEqual(mode, 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.config.audit_dir).st_mode), 0o700)

    def test_query_not_logged(self):
        self.request("GET", "/v1/whoami?token=abc")
        self.assertEqual(self.audit_lines()[-1]["path"], "/v1/whoami")

    def test_audit_failure_refuses_all_but_health(self):
        class BrokenAudit:
            def append(self, record):
                raise OSError("disk full")
        self.app.audit = BrokenAudit()
        status, body, _ = self.request("GET", "/v1/whoami")
        self.assertEqual(status, 503)
        self.assertNotIn("device", body)
        status, _, _ = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.whois.identity = Identity(OWNER, "nOTHER1CNTRL", "x", ())
        status, _, _ = self.request("GET", "/health")
        self.assertEqual(status, 403)

    def test_audit_dir_unwritable(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w"):
            pass
        self.app.audit = AuditLog(os.path.join(blocker, "audit"))
        status, _, _ = self.request("GET", "/v1/whoami")
        self.assertEqual(status, 503)


class BindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = BridgeApp(make_config(self.tmp.name), whois=StubWhois())

    def test_refusals(self):
        for host in ["0.0.0.0", "::", "192.168.1.50", "8.8.8.8", "localhost"]:
            with self.subTest(host=host), self.assertRaises(ConfigError):
                make_server(self.app, host=host, port=0, allow_loopback_for_tests=True)
        with self.assertRaises(ConfigError):
            make_server(self.app, host="127.0.0.1", port=0)          # no test flag
        with self.assertRaises(ConfigError):
            make_server(self.app, host="127.0.0.1", port=8765)       # no test flag

    def test_address_not_on_host_reported(self):
        # Simulate binding the configured vpn address on a host that doesn't have it,
        # without actually binding anything.
        err = OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")
        with mock.patch.object(server_mod, "BridgeHTTPServer", side_effect=err):
            with self.assertRaisesRegex(BindError, "not on this host"):
                make_server(self.app)

    def test_handler_timeout_is_short(self):
        self.assertLessEqual(server_mod.BridgeHandler.timeout, 30)


class TLSTests(unittest.TestCase):
    def test_context_settings(self):
        ctx = make_tls_context(None, None, load=False)
        self.assertEqual(ctx.protocol, ssl.PROTOCOL_TLS_SERVER)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertTrue(ctx.options & ssl.OP_NO_COMPRESSION)

    def test_missing_cert_files_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp, tls_cert=os.path.join(tmp, "no.crt"),
                              tls_key=os.path.join(tmp, "no.key"))
            app = BridgeApp(cfg, whois=StubWhois())
            with self.assertRaisesRegex(BindError, "TLS"):
                make_server(app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)

    def test_server_socket_wrapped(self):
        # No certificate exists or is created: check the listening socket gets wrapped with
        # the handshake deferred to the request thread. A real handshake needs a cert (B5).
        with tempfile.TemporaryDirectory() as tmp:
            app = BridgeApp(make_config(tmp), whois=StubWhois())
            ctx = make_tls_context(None, None, load=False)
            srv = make_server(app, host="127.0.0.1", port=0, allow_loopback_for_tests=True,
                              tls_context=ctx)
            try:
                self.assertIsInstance(srv.socket, ssl.SSLSocket)
                self.assertFalse(srv.socket.do_handshake_on_connect)
                self.assertTrue(srv.tls)
                self.assertTrue(server_mod.describe(srv).startswith("https://127.0.0.1:"))
            finally:
                srv.server_close()


class RouterTemplateTests(unittest.TestCase):
    def setUp(self):
        self.r = server_mod.Router()
        self.exact = lambda ctx: (200, {})
        self.tmpl = lambda ctx: (200, {})
        self.r.add("GET", "/v1/journal", self.exact)
        self.r.add("GET", "/v1/journal/<date>", self.tmpl)
        self.r.add("POST", "/v1/alerts/<key>/ack", self.tmpl)

    def test_template_matches_one_segment_and_decodes_it(self):
        self.assertEqual(self.r.resolve("GET", "/v1/journal/2026-12-18"), (self.tmpl, {"date": "2026-12-18"}, None))
        h, params, miss = self.r.resolve("POST", "/v1/alerts/linux%3Astalled%3Aa%2Fb/ack")
        self.assertEqual((h, params), (self.tmpl, {"key": "linux:stalled:a/b"}))

    def test_exact_wins_and_match_keeps_its_old_shape(self):
        self.assertEqual(self.r.match("GET", "/v1/journal"), (self.exact, None))
        self.assertEqual(self.r.match("GET", "/v1/journal/x"), (self.tmpl, None))

    def test_misses(self):
        self.assertEqual(self.r.resolve("GET", "/v1/journal/")[2], 404)           # empty segment
        self.assertEqual(self.r.resolve("GET", "/v1/journal/a/b")[2], 404)        # too many segments
        self.assertEqual(self.r.resolve("GET", "/v1/alerts/k")[2], 404)
        self.assertEqual(self.r.resolve("DELETE", "/v1/journal/x")[2], 405)
        self.assertEqual(self.r.resolve("GET", "/v1/alerts/k/ack")[2], 405)

    def test_bad_templates_and_duplicates_refused(self):
        with self.assertRaises(ValueError):
            self.r.add("GET", "/v1/x/pre<fix>", self.tmpl)
        with self.assertRaises(ValueError):                       # same shape, different name: a clash
            self.r.add("GET", "/v1/journal/<other>", self.tmpl)
        self.r.add("PUT", "/v1/journal/<date>", self.tmpl)        # same template, new method: fine


if __name__ == "__main__":
    unittest.main()
