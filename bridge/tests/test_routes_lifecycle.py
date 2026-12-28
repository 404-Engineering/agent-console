"""Lifecycle routes over HTTP: the real app on 127.0.0.1 port 0, fake whois, fake herdr and a
fake runner only. No recipe runs for real."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os

from console_bridge.lifecycle import RunResult

from tests.test_control_routes import IPHONE, RoutesCase, write
from tests.test_server import MAC, OWNER, PEER, SELF

HOME = "/home/user"
DEPT_JSON = {"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"], "start": ["herdr", "agent", "start", "eng"]},
    {"id": "research", "name": "Research", "folder": "agents/research", "server_id": "linux",
     "workspaces": ["research"]},
    {"id": "sensitive", "name": "Sensitive", "folder": "agents/sensitive", "server_id": "linux",
     "workspaces": ["sensitive"], "sensitive": True, "stop": ["~/bin/sensitive-stop"]},
    {"id": "ops", "name": "Ops", "folder": "agents/ops", "server_id": "linux",
     "workspaces": ["ops"], "start": ["~/bin/ops-start"], "stop": ["~/bin/ops-stop"]},
]}


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, cwd, env, timeout):
        self.calls.append((tuple(argv), cwd))
        return RunResult(0, "ok\n")


class LifecycleRoutesTest(RoutesCase):
    # AP2: the Runtime registers the lifecycle routes itself (read-write mode); the test hands
    # it the fake runner and home through the Runtime's keywords.
    def runtime_kwargs(self):
        self.runner = Runner()
        return {"lifecycle_runner": self.runner, "lifecycle_home": HOME,
                "lifecycle_push_async": False}

    def setUp(self):
        super().setUp()
        write(self.config.departments_path, json.dumps(DEPT_JSON))
        for name in ("workshop", "research", "sensitive", "ops"):
            os.makedirs(os.path.join(self.config.agents_root, name), exist_ok=True)
        self.lc = self.rt.lifecycle

    def test_department_start_and_confirm_over_http(self):
        status, body = self.post("/v1/departments/ops/start", {})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["argv"]), ("3", [HOME + "/bin/ops-start"]))
        status, listing = self.request("GET", "/v1/pending")
        self.assertEqual([x["id"] for x in listing["pending"]], [p["id"]])
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"], "typed_name": "Ops"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runner.calls,
                         [((HOME + "/bin/ops-start",), os.path.join(self.config.agents_root, "ops"))])
        lines = [l for l in self.audit_lines() if l.get("event") == "lifecycle"]
        self.assertEqual([l["result"] for l in lines], ["received", "pending", "running", "done"])

    def test_department_stop_and_sensitive_push(self):
        status, body = self.post("/v1/departments/sensitive/stop", {})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual(p["tier"], "3T")
        self.clock.t += 6
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"],
                                                 "typed_name": "Sensitive"})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_session_stop_over_http(self):
        status, body = self.post("/v1/sessions/term_aaa2/stop", {})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w1:p2", "text": "/exit"})])
        self.assertEqual(self.runner.calls, [])

    def test_refusals_over_http(self):
        self.assertEqual(self.post("/v1/departments/nope/start", {})[0], 404)
        self.assertEqual(self.post("/v1/departments/research/start", {})[1]["code"], "no_recipe")
        self.assertEqual(self.post("/v1/departments/workshop/start", {})[1]["code"], "duplicate")
        self.assertEqual(self.post("/v1/departments/..%2Fops/start", {})[0], 400)
        self.assertEqual(self.post("/v1/departments/ops%3Brm/start", {})[0], 400)
        self.assertEqual(self.post("/v1/sessions/term_aaa1/stop", {})[1]["code"], "agent_busy")
        self.assertEqual(self.post("/v1/departments/ops/restart", {})[0], 404)
        self.assertEqual(self.runner.calls, [])

    def test_pause_flag_over_http(self):
        write(self.rt.pause_flag_path, '{"reason": "weekly"}')
        self.assertEqual(self.post("/v1/departments/ops/start", {})[1]["code"], "paused")
        self.assertEqual(self.post("/v1/departments/ops/stop", {})[0], 202)

    def test_body_must_be_empty_object(self):
        for body in ({"argv": ["sh", "-c", "id"]}, {"cmd": "id"}, {"terminal_id": "x"}):
            with self.subTest(body=body):
                status, out = self.post("/v1/departments/ops/start", body)
                self.assertEqual(status, 400, out)
        self.assertEqual(self.post("/v1/departments/ops/start", None, raw="")[0], 400)
        self.assertEqual(self.post("/v1/departments/ops/start", None, raw="[]")[0], 400)
        self.assertEqual(self.post("/v1/departments/ops/start", {}, ctype="text/plain")[0], 415)
        self.assertEqual(self.post("/v1/departments/ops/start", None,
                                   raw=json.dumps({"x": "y" * 2000}))[0], 413)
        self.assertEqual(self.runner.calls, [])

    def test_origin_refused_and_audited(self):
        h = {"Origin": "https://example.com"}
        for path in ("/v1/departments/ops/start", "/v1/departments/ops/stop",
                     "/v1/sessions/term_aaa2/stop"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {}, headers=h), (403, {"error": "forbidden"}))
        # FX1 (SR1 F1): refused at the front door (`request.refused`) before the route's own
        # check (`lifecycle`); either line counts.
        refused = [l for l in self.audit_lines()
                   if l.get("event") in ("lifecycle", "request.refused")
                   and l.get("code") == "browser_origin"]
        self.assertEqual(len(refused), 3)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.fake.inputs(), [])

    def test_methods(self):
        self.assertEqual(self.request("GET", "/v1/departments/ops/start")[0], 405)
        self.assertEqual(self.request("GET", "/v1/sessions/term_aaa2/stop")[0], 405)

    def test_peers_and_strangers(self):
        cases = [(PEER, "tagged-devices", ("tag:agent-server",)), ("nOTHER1CNTRL", OWNER, ()),
                 (MAC, "someone@example.com", ()), (MAC, OWNER, ("tag:x",)), (SELF, OWNER, ())]
        for node, user, tags in cases:
            self.as_node(node, user, tags)
            for path in ("/v1/departments/ops/start", "/v1/departments/ops/stop",
                         "/v1/sessions/term_aaa2/stop"):
                with self.subTest(node=node, user=user, path=path):
                    self.assertEqual(self.post(path, {}), (403, {"error": "forbidden"}))
        self.assertEqual(self.runner.calls, [])

    def test_other_device_cannot_confirm(self):
        p = self.post("/v1/departments/ops/start", {})[1]["pending"]
        self.as_node(IPHONE)
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"], "typed_name": "Ops"})
        self.assertEqual((status, body["code"]), (404, "no_such_pending"))
        self.assertEqual(self.runner.calls, [])

    def post_routes(self):
        r = self.rt.app.router
        return set(["/".join(segs) for segs, m in r._templates if "POST" in m]
                   + [p for p, m in r._routes.items() if "POST" in m])

    def test_lifecycle_write_routes_present(self):
        # The complete write-route list is checked in test_control_routes (AP2).
        self.assertTrue({"/v1/departments/<id>/start", "/v1/departments/<id>/stop",
                         "/v1/sessions/<terminal_id>/stop"} <= self.post_routes())


if __name__ == "__main__":
    import unittest
    unittest.main()
