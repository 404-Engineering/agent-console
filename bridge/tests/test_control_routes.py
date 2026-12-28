"""Control routes over HTTP: the real app on 127.0.0.1 port 0, fake whois, fake herdr only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from console_bridge import app as app_mod
from console_bridge import prompt_parse
from console_bridge.devices import Device, save_devices
from console_bridge.herdr_client import HerdrClient
from console_bridge.server import make_server
from console_bridge.whois import Identity

from tests.test_control import (DEPTS, IDLE, NOW, PERM, PERM_HASH, Clock, FakeNotifier,
                                make_snapshot)
from tests.test_herdr_input import InputFakeHerdr
from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config

IPHONE = "nIPHONE1CNTRL"
DEPT_JSON = {"departments": [
    {"id": d.id, "name": d.name, "folder": d.folder, "server_id": d.server_id,
     "workspaces": list(d.workspaces), "sensitive": d.sensitive} for d in DEPTS]}


WRITE_ROUTES = sorted([
    ("POST", "/v1/input/text"), ("POST", "/v1/input/keys"), ("POST", "/v1/approve"),
    ("POST", "/v1/confirm"), ("GET", "/v1/pending"), ("POST", "/v1/pending/<id>/cancel"),
    ("POST", "/v1/departments/<id>/start"), ("POST", "/v1/departments/<id>/stop"),
    ("POST", "/v1/sessions/<terminal_id>/stop"),
    ("POST", "/v1/waiting/<id>/answer"), ("POST", "/v1/waiting/<id>/seen"),
    ("POST", "/v1/alerts/<key>/ack"),
])


def all_routes(router):
    """Every (method, path) on a Router, templates written with their <names>."""
    out = [(m, p) for p, ms in router._routes.items() for m in ms]
    out += [(m, "/".join(segs)) for segs, ms in router._templates for m in ms]
    return sorted(out)


def write_routes(router):
    """Non-GET routes, plus GET /v1/pending (control's listing exists only with control)."""
    return sorted((m, p) for m, p in all_routes(router) if m != "GET" or p == "/v1/pending")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class RoutesCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="c1r-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        t = self.tmp
        self.fake = InputFakeHerdr(make_snapshot(), screens={"w2:p1": PERM, "w1:p2": IDLE})
        self.addCleanup(self.fake.kill)
        self.config = make_config(
            t, state_dir=os.path.join(t, "state"), agents_root=os.path.join(t, "agents"),
            departments_path=os.path.join(t, "config", "departments.json"),
            notify_path=os.path.join(t, "config", "notify.json"),
            herdr_socket=self.fake.path, herdr_bin=os.path.join(t, "no-herdr"),
            transcripts_root=os.path.join(t, "transcripts"), repos=[], read_only=False)
        save_devices(self.config.devices_path, [Device("Mac", MAC), Device("iPhone", IPHONE)], SELF)
        write(self.config.departments_path, json.dumps(DEPT_JSON))
        self.notifier = FakeNotifier()
        self.whois = StubWhois()
        self.clock = Clock()
        self.rt = app_mod.Runtime(
            self.config, whois=self.whois, client=HerdrClient(self.fake.path, timeout=2),
            notifier=self.notifier, clock=self.clock, jobs_source=lambda: ([], None),
            load_probe=lambda: None, tick_s=3600, stream=False, control_push_async=False,
            **self.runtime_kwargs())
        self.rt.prime()
        self.srv = make_server(self.rt.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        th = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()

        def stop():
            self.srv.shutdown()
            self.rt.stop()
            self.srv.server_close()
            th.join(5)
        self.addCleanup(stop)

    def runtime_kwargs(self):
        """Extra Runtime keywords for subclasses (e.g. the lifecycle runner)."""
        return {}

    def request(self, method, path, body=None, headers=None, raw=None, ctype="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            data = raw if raw is not None else (json.dumps(body) if body is not None else None)
            h = dict(headers or {})
            if data is not None and ctype:
                h["Content-Type"] = ctype
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            out = resp.read()
            return resp.status, (json.loads(out) if out else None)
        finally:
            conn.close()

    def post(self, path, body, **kw):
        return self.request("POST", path, body, **kw)

    def as_node(self, node, user=OWNER, tags=()):
        self.whois.identity = Identity(user, node, "x.example.ts.net", tuple(tags))

    def audit_lines(self):
        out = []
        d = self.config.audit_dir
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name)) as f:
                out += [json.loads(l) for l in f]
        return out


class RoutesTest(RoutesCase):
    def test_tier1_text_over_http_and_last_sent_in_state(self):
        status, body = self.post("/v1/input/text", {"terminal_id": "term_aaa2", "text": "run the tests"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w1:p2", "text": "run the tests"})])
        status, state = self.request("GET", "/v1/state")
        self.assertEqual(status, 200)
        s = {x["terminal_id"]: x for x in state["sessions"]}
        self.assertEqual((s["term_aaa2"]["last_sent"], s["term_aaa2"]["last_sent_at"]), ("run the tests", NOW))
        self.assertIsNone(s["term_aaa1"]["last_sent"])
        control_lines = [l for l in self.audit_lines() if l.get("event") == "control"]
        self.assertEqual([l["result"] for l in control_lines], ["received", "sending", "sent"])

    def test_pending_confirm_over_http(self):
        status, body = self.post("/v1/approve", {"terminal_id": "term_bbb1", "option": "1",
                                                 "prompt_hash": PERM_HASH})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        status, listing = self.request("GET", "/v1/pending")
        self.assertEqual((status, listing["total"]), (200, 1))
        self.assertEqual(listing["pending"][0]["id"], p["id"])
        # another listed device sees none and can't confirm it
        self.as_node(IPHONE)
        self.assertEqual(self.request("GET", "/v1/pending")[1]["total"], 0)
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual((status, body["code"]), (404, "no_such_pending"))
        self.as_node(MAC)
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_keys", {"pane_id": "w2:p1", "keys": ["1"]})])

    def test_origin_refused_on_every_control_route(self):
        h = {"Origin": "https://example.com"}
        for path, body in (("/v1/input/text", {"terminal_id": "term_aaa2", "text": "x"}),
                           ("/v1/input/keys", {"terminal_id": "term_aaa1", "keys": ["esc"]}),
                           ("/v1/approve", {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH}),
                           ("/v1/confirm", {"id": "x", "hash": "y"})):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, body, headers=h), (403, {"error": "forbidden"}))
        self.assertEqual(self.request("GET", "/v1/pending", headers=h), (403, {"error": "forbidden"}))
        self.assertEqual(self.fake.inputs(), [])
        self.assertTrue(any(l.get("code") == "browser_origin" for l in self.audit_lines()))

    def test_content_type_and_body_rules(self):
        body = {"terminal_id": "term_aaa2", "text": "x"}
        self.assertEqual(self.post("/v1/input/text", body, ctype="text/plain")[0], 415)
        self.assertEqual(self.post("/v1/input/text", body, ctype=None)[0], 415)
        self.assertEqual(self.post("/v1/input/text", None, raw="", ctype="application/json")[0], 400)
        self.assertEqual(self.post("/v1/input/text", None, raw="[1]")[0], 400)
        self.assertEqual(self.post("/v1/input/text", dict(body, extra=1)),
                         (400, {"error": "bad request", "field": "extra"}))
        big = json.dumps({"terminal_id": "term_aaa2", "text": "y" * 40000})
        self.assertEqual(self.post("/v1/input/text", None, raw=big)[0], 413)
        self.assertEqual(self.post("/v1/input/text", body,
                                   ctype="application/json; charset=utf-8")[0], 200)
        self.assertEqual(len(self.fake.inputs()), 1)

    def test_methods(self):
        self.assertEqual(self.request("GET", "/v1/input/text")[0], 405)
        self.assertEqual(self.request("GET", "/v1/confirm")[0], 405)
        self.assertEqual(self.post("/v1/pending", {})[0], 405)

    def test_peers_and_strangers_never_reach_control(self):
        cases = [(PEER, "tagged-devices", ("tag:agent-server",)), ("nOTHER1CNTRL", OWNER, ()),
                 (MAC, "someone@example.com", ()), (MAC, OWNER, ("tag:x",)), (SELF, OWNER, ())]
        for node, user, tags in cases:
            self.as_node(node, user, tags)
            for path in ("/v1/input/text", "/v1/input/keys", "/v1/approve", "/v1/confirm"):
                with self.subTest(node=node, user=user, path=path):
                    self.assertEqual(self.post(path, {"terminal_id": "term_aaa2", "text": "x"}),
                                     (403, {"error": "forbidden"}))
        self.assertEqual(self.fake.inputs(), [])

    def test_secret_refused_over_http(self):
        status, body = self.post("/v1/input/text", {"terminal_id": "term_aaa2",
                                                    "text": "token glpat-EXAMPLEEXAMPLEEXAMPLE"})
        self.assertEqual((status, body["code"]), (422, "secret_text"))
        self.assertNotIn("glpat-EXAMPLE", json.dumps(self.audit_lines()))
        self.assertEqual(self.fake.inputs(), [])

    def test_prompt_card_masked_in_state(self):
        screen = PERM.replace("rm -rf /tmp/example-build                 ",
                              "curl -H 'x: glpat-EXAMPLEEXAMPLE1234' h ")
        self.fake.screens["w2:p1"] = screen
        for rec in self.fake.snapshot["panes"] + self.fake.snapshot["agents"]:
            if rec["terminal_id"] == "term_bbb1":
                rec["revision"] = 8                 # the feed re-reads a screen when it moves
        self.rt.prime()
        status, state = self.request("GET", "/v1/state")
        card = {x["terminal_id"]: x for x in state["sessions"]}["term_bbb1"]["prompt_card"]
        self.assertTrue(card["secret_suspected"])
        self.assertNotIn("glpat", json.dumps(state))
        h = prompt_parse.parse_prompt(screen).prompt_hash
        self.assertEqual(card["prompt_hash"], h)
        # the masked card's hash still approves
        status, body = self.post("/v1/approve", {"terminal_id": "term_bbb1", "option": "3", "prompt_hash": h})
        self.assertEqual(status, 202, body)

    def test_no_other_write_routes(self):
        # AP2: the complete list of write routes in read-write mode (C1 control, C3 lifecycle,
        # C4 waiting answer, AP1 alert ack). GET /v1/pending counts as a write route: it exists
        # only with control. Nothing else may take a non-GET method.
        self.assertEqual(write_routes(self.rt.app.router), WRITE_ROUTES)
        for p in ("/v1/run", "/v1/exec", "/v1/server/stop", "/v1/takeover", "/v1/input"):
            self.assertEqual(self.post(p, {})[0], 404)


if __name__ == "__main__":
    unittest.main()
