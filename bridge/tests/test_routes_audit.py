"""Audit routes over HTTP: the real server on 127.0.0.1 port 0, fake whois."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import csv
import http.client
import io
import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from console_bridge import audit_query as aq
from console_bridge import routes_audit
from console_bridge.audit import AuditError
from console_bridge.devices import Device, save_devices
from console_bridge.server import BridgeApp, Caller, make_server
from console_bridge.whois import Identity

from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config


def line(ts, **kw):
    return json.dumps(dict(ts=ts, **kw), separators=(",", ":")) + "\n"


class AuditRoutesCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(self.tmp.name)
        save_devices(self.config.devices_path, [Device("Mac", MAC)], SELF)
        self.whois = StubWhois()
        self.app = BridgeApp(self.config, whois=self.whois)
        self.rt = types.SimpleNamespace(config=self.config, app=self.app)
        routes_audit.register_routes(self.app.router, self.rt)
        self.srv = make_server(self.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05},
                             daemon=True)
        t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        os.makedirs(self.config.audit_dir, exist_ok=True)

    def seed(self, month, *lines):
        with open(os.path.join(self.config.audit_dir, month + ".jsonl"), "a") as f:
            f.write("".join(lines))

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            r = conn.getresponse()
            data = r.read()
            return r.status, (json.loads(data) if data else None)
        finally:
            conn.close()

    def all_lines(self):
        out = []
        for n in sorted(os.listdir(self.config.audit_dir)):
            with open(os.path.join(self.config.audit_dir, n)) as f:
                for l in f:
                    try:
                        out.append(json.loads(l))
                    except ValueError:
                        pass
        return out


class ListTests(AuditRoutesCase):
    def setUp(self):
        super().setUp()
        self.seed("2026-11", line("2026-11-30T10:00:00Z", device="Mac", action="text", tier="T1",
                                  result="sent", server="linux", terminal_id="t1"))
        self.seed("2026-12", line("2026-12-01T10:00:00Z", device="iPhone", action="approve",
                                  tier="T3", result="refused", server="linux", terminal_id="t2",
                                  department_id="eng"), "garbage\n")

    def test_list_and_filters(self):
        s, b = self.get("/v1/audit?device=Mac&action=text")
        self.assertEqual(s, 200, b)
        self.assertEqual([r["terminal_id"] for r in b["rows"]], ["t1"])
        self.assertEqual(b["filter"], {"device": "Mac", "action": "text"})
        for q, expect in (("tier=T3", ["t2"]), ("result=refused", ["t2"]), ("session=t2", ["t2"]),
                          ("department=eng", ["t2"]), ("server=linux&since=2026-12-01", ["t2"]),
                          ("until=2026-11-30", ["t1"])):
            s, b = self.get("/v1/audit?" + q)
            ids = [r["terminal_id"] for r in b["rows"] if "terminal_id" in r]
            self.assertEqual((s, ids), (200, expect), q)

    def test_paging_and_malformed(self):
        s, b = self.get("/v1/audit?limit=1&action=text&action=approve")
        self.assertEqual((s, b["count"]), (200, 1))
        self.assertEqual(b["malformed_skipped"], 1)
        self.assertEqual(b["rows"][0]["terminal_id"], "t2")
        s, b2 = self.get("/v1/audit?limit=1&action=text&action=approve&cursor=" + b["next_cursor"])
        self.assertEqual([r["terminal_id"] for r in b2["rows"]], ["t1"])
        self.assertIsNone(b2["next_cursor"])

    def test_limit_clamped(self):
        s, b = self.get("/v1/audit?limit=999999")
        self.assertEqual((s, b["limit"]), (200, aq.MAX_PAGE))

    def test_bad_input_400(self):
        for q, field in (("since=nope", "since"), ("cursor=zzz", "cursor"), ("limit=abc", "limit"),
                         ("until=2026-99-99", "until")):
            s, b = self.get("/v1/audit?" + q)
            self.assertEqual((s, b), (400, {"error": "bad request", "field": field}), q)

    def test_secret_recut(self):
        self.seed("2026-12", line("2026-12-02T00:00:00Z", text="token sk-ant-" + "z" * 30))
        s, b = self.get("/v1/audit?limit=1")
        self.assertNotIn("sk-ant", json.dumps(b))

    def test_list_does_not_write_audit_export(self):
        self.get("/v1/audit")
        self.assertFalse([l for l in self.all_lines() if l.get("event") == "audit_export"])


class ExportTests(AuditRoutesCase):
    def setUp(self):
        super().setUp()
        self.seed("2026-12", line("2026-12-01T10:00:00Z", device="Mac", action="text", result="sent",
                                  text="=1+1"),
                  line("2026-12-02T10:00:00Z", device="iPhone", action="keys", result="sent"))

    def test_json_export_and_audit_line(self):
        s, b = self.get("/v1/audit/export?format=json&device=Mac")
        self.assertEqual(s, 200, b)
        self.assertEqual((b["row_count"], b["truncated"], len(b["rows"])), (1, False, 1))
        line_ = [l for l in self.all_lines() if l.get("event") == "audit_export"]
        self.assertEqual(len(line_), 1)
        self.assertEqual(line_[0]["device"], "Mac")
        self.assertEqual(line_[0]["filter"], {"device": "Mac"})
        self.assertEqual((line_[0]["row_count"], line_[0]["format"]), (1, "json"))

    def test_csv_export_is_neutralised(self):
        s, b = self.get("/v1/audit/export?format=csv")
        self.assertEqual((s, b["format"], b["row_count"]), (200, "csv", 2))
        rows = list(csv.reader(io.StringIO(b["content"])))
        self.assertEqual(len(rows), 3)
        self.assertIn("'=1+1", [c for r in rows for c in r])
        self.assertNotIn("=1+1", [c for r in rows for c in r])

    def test_bad_format_400_and_nothing_logged(self):
        for q in ("", "?format=xml", "?format="):
            s, b = self.get("/v1/audit/export" + q)
            self.assertEqual((s, b["field"]), (400, "format"))
        self.assertFalse([l for l in self.all_lines() if l.get("event") == "audit_export"])

    def test_audit_line_written_before_data_returned(self):
        order = []
        real = self.app.audit.append

        def spy(rec):
            if rec.get("event") == "audit_export":
                order.append("logged")
            return real(rec)
        real_csv = aq.to_csv

        def spy_csv(rows):
            order.append("built")
            return real_csv(rows)
        # to_csv runs after the log line; export_rows (the data read) runs before it, so
        # check the log line precedes the response body: the line exists when we get data.
        with mock.patch.object(self.app.audit, "append", spy), mock.patch.object(aq, "to_csv", spy_csv):
            s, b = self.get("/v1/audit/export?format=csv")
        self.assertEqual(s, 200)
        self.assertEqual(order, ["logged", "built"])

    def test_no_data_when_audit_line_fails(self):
        real = self.app.audit.append

        def boom(rec):
            if rec.get("event") == "audit_export":
                raise AuditError("disk full")
            return real(rec)
        with mock.patch.object(self.app.audit, "append", boom):
            s, b = self.get("/v1/audit/export?format=json")
        self.assertEqual((s, b), (503, {"error": "unavailable"}))

    def test_export_cap_reported(self):
        self.seed("2026-12", *[line("2026-12-03T00:00:00Z", n=i) for i in range(30)])
        rows, truncated, _ = aq.export_rows(self.config.audit_dir, max_rows=10)
        self.assertEqual((len(rows), truncated), (10, True))
        # through the route: patch the default the route uses
        orig = aq.export_rows
        with mock.patch.object(aq, "export_rows", lambda d, f=None: orig(d, f, max_rows=10)):
            s, b = self.get("/v1/audit/export?format=json")
        self.assertEqual((s, b["row_count"], b["truncated"]), (200, 10, True))
        logged = [l for l in self.all_lines() if l.get("event") == "audit_export"][-1]
        self.assertTrue(logged["truncated"])


class GateTests(AuditRoutesCase):
    def test_peers_refused_at_the_gate(self):
        self.whois.identity = Identity(OWNER, PEER, "peer.example.ts.net", ())
        for path in ("/v1/audit", "/v1/audit/export?format=json"):
            self.assertEqual(self.get(path), (403, {"error": "forbidden"}))
        self.assertFalse([l for l in self.all_lines() if l.get("event") == "audit_export"])

    def test_unlisted_and_wrong_user_refused(self):
        self.whois.identity = Identity(OWNER, "nUNLISTED1CNTRL", "x.example.ts.net", ())
        self.assertEqual(self.get("/v1/audit")[0], 403)
        self.whois.identity = Identity("other@example.com", MAC, "mac.example.ts.net", ())
        self.assertEqual(self.get("/v1/audit")[0], 403)

    def test_handler_refuses_a_non_device_role_itself(self):
        router = self.app.router
        handler, _, _ = router.resolve("GET", "/v1/audit/export")
        peer = Caller(role="peer", device_name=None, node=PEER, node_name="p", user=OWNER)
        ctx = types.SimpleNamespace(caller=peer, query={"format": ["json"]})
        self.assertEqual(handler(ctx), (403, {"error": "forbidden"}))
        self.assertFalse([l for l in self.all_lines() if l.get("event") == "audit_export"])


if __name__ == "__main__":
    unittest.main()
