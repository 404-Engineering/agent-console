"""AP2 integration: the real Runtime on 127.0.0.1 port 0 in read-only and read-write mode.

Fake whois, the input-capable fake herdr (nothing reaches a real herdr), a fake recipe runner,
a fake peer health check, and temp folders for everything. Covers every route in both modes,
peers reaching only /health, Origin refused on writes, the exact write-route list, W2 (jobs to
departments, session crons, peers, pause flag), search and transcripts, and that every thread
and child process is gone after shutdown.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from datetime import datetime, timezone

from console_bridge import app as app_mod
from console_bridge.devices import Device, save_devices
from console_bridge.herdr_client import HerdrClient
from console_bridge.lifecycle import RunResult
from console_bridge.readers import jobs as jobs_mod
from console_bridge.server import make_server
from console_bridge.whois import Identity

from tests.test_app_integration import children
from tests.test_control import IDLE, PERM, PERM_HASH, Clock, FakeNotifier, make_snapshot
from tests.test_control_routes import WRITE_ROUTES, all_routes, write_routes
from tests.test_herdr_input import InputFakeHerdr
from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config

IPHONE = "nIPHONE1CNTRL"
NOW = 1797606000.0                      # 2026-12-18 (test_control's clock)
DAY = 86400.0
SID = "aaaaaaaa-1111-2222-3333-444444444444"
OLD_SID = "bbbbbbbb-1111-2222-3333-444444444444"
PEER_URL = "http://100.100.100.2:8765/health"
WAITING_ID = "2026-12-18-workshop-001"

DEPT_JSON = {"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"]},
    {"id": "research", "name": "Research", "folder": "agents/research", "server_id": "linux",
     "workspaces": ["research"]},
    {"id": "sensitive", "name": "Sensitive", "folder": "agents/sensitive", "server_id": "linux",
     "workspaces": ["sensitive"], "sensitive": True, "jobs": ["sensitive-morning.timer"]},
    {"id": "ops", "name": "Ops", "folder": "agents/ops", "server_id": "linux",
     "workspaces": ["ops"], "start": ["~/bin/ops-start"], "stop": ["~/bin/ops-stop"]},
]}

MORNING = jobs_mod.Job(
    label="sensitive-morning", kind="systemd", server_id="linux", department_id=None,
    schedule=jobs_mod.Schedule("America/New_York", (jobs_mod.CalendarEntry(
        9, 35, weekdays=frozenset(range(5))),)),
    next_expected_at=None)

# Every GET route a device can read, in both modes (paths filled in by the test).
READ_PATHS = ["/v1/whoami", "/v1/state", "/v1/jobs", "/v1/waiting", "/v1/usage", "/v1/usage/history", "/v1/graph",
              "/v1/kanban", "/v1/alerts", "/v1/journal", "/v1/journal/2026-12-18", "/v1/devices",
              "/v1/audit", "/v1/audit/export?format=json", "/v1/search?q=zebra",
              "/v1/transcripts/" + SID]
# Every write route with a body that passes its shape checks.
WRITE_CALLS = [
    ("POST", "/v1/input/text", {"terminal_id": "term_aaa2", "text": "run the tests"}),
    ("POST", "/v1/input/keys", {"terminal_id": "term_aaa2", "keys": ["esc"]}),
    ("POST", "/v1/approve", {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH}),
    ("POST", "/v1/confirm", {"id": "nope", "hash": "nope"}),
    ("GET", "/v1/pending", None),
    ("POST", "/v1/departments/ops/start", {}),
    ("POST", "/v1/departments/ops/stop", {}),
    ("POST", "/v1/sessions/term_aaa2/stop", {}),
    ("POST", "/v1/waiting/%s/answer" % WAITING_ID, {"answer": "A"}),
    ("POST", "/v1/alerts/linux:usage_floor:weekly/ack", None),
]


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def transcript(texts, ts, cwd="/home/user/agents/workshop"):
    out = []
    for i, t in enumerate(texts):
        out.append(json.dumps({"type": "user", "timestamp": iso(ts + i), "cwd": cwd,
                               "message": {"role": "user", "content": t}}))
    return "\n".join(out) + "\n"


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, cwd, env, timeout):
        self.calls.append((tuple(argv), cwd))
        return RunResult(0, "ok\n")


class Peer:
    """The fake peer health check: answers from `up`, records every URL asked."""

    def __init__(self):
        self.up = True
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.up


class Base:
    READ_ONLY = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ap2-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        t = self.tmp
        self.fake = InputFakeHerdr(make_snapshot(), screens={"w2:p1": PERM, "w1:p2": IDLE})
        self.addCleanup(self.fake.kill)
        self.config = make_config(
            t, state_dir=os.path.join(t, "state"), agents_root=os.path.join(t, "agents"),
            departments_path=os.path.join(t, "config", "departments.json"),
            notify_path=os.path.join(t, "config", "notify.json"),
            herdr_socket=self.fake.path, herdr_bin=os.path.join(t, "no-herdr"),
            transcripts_root=os.path.join(t, "transcripts"), repos=[],
            read_only=self.READ_ONLY, peer_health_urls={"mac": PEER_URL})
        save_devices(self.config.devices_path, [Device("Mac", MAC), Device("iPhone", IPHONE)], SELF)
        write(self.config.departments_path, json.dumps(DEPT_JSON))
        for name in ("workshop", "research", "sensitive", "ops"):
            os.makedirs(os.path.join(self.config.agents_root, name), exist_ok=True)
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 19, "weekly_pct": 25, "source": "manual"}))
        write(os.path.join(self.config.agents_root, "waiting", "w1.md"),
              "---\nid: %s\nstatus: open\nkind: decision\nfrom: workshop\n"
              "created: 2026-12-18T09:00\noptions: [A, B]\n---\nPick one.\n" % WAITING_ID)
        write(os.path.join(self.config.state_dir, "session-crons.json"), json.dumps([
            {"label": "coordinator-check", "department": "workshop", "created_at": NOW - 6 * DAY,
             "expires_at": NOW + 3600}]))
        proj = os.path.join(self.config.transcripts_root, "-home-user-agents-workshop")
        write(os.path.join(proj, SID + ".jsonl"),
              transcript(["find the zebra", "another zebra here", "zebra three", "GITLAB_TOKEN=abcdefgh12345678"],
                         NOW - 3600))
        write(os.path.join(proj, OLD_SID + ".jsonl"), transcript(["ancient zebra"], NOW - 100 * DAY))
        self.clock = Clock(NOW)
        self.notifier = FakeNotifier()
        self.whois = StubWhois()
        self.runner = Runner()
        self.peer = Peer()
        ps_text = "  PID  PPID                  STARTED COMMAND\n"
        self.before_threads = {th.ident for th in threading.enumerate()}
        self.before_children = children()
        self.rt = app_mod.Runtime(
            self.config, whois=self.whois, client=HerdrClient(self.fake.path, timeout=2),
            notifier=self.notifier, clock=self.clock, jobs_source=lambda: ([MORNING], None),
            ps_runner=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=ps_text),
            load_probe=lambda: None, tick_s=3600, watcher_settle_s=0, control_push_async=False,
            peer_check=self.peer, peer_tick_s=3600, search_tick_s=3600, search_rate_limit=5,
            lifecycle_runner=self.runner, lifecycle_home="/home/user")
        self.rt.start()
        self.srv = make_server(self.rt.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        self.http = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05},
                                     daemon=True)
        self.http.start()
        self.stopped = False
        self.addCleanup(self.shutdown)
        self.wait_for(lambda: len(self.rt.store.sessions()) >= 4)
        self.wait_for(lambda: self.rt.search_last is not None)
        self.wait_for(lambda: bool(self.peer.urls))

    # ---------------------------------------------------------------- helpers
    def wait_for(self, pred, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.02)
        self.fail("timed out waiting")

    def shutdown(self):
        if self.stopped:
            return
        self.stopped = True
        self.srv.shutdown()
        self.rt.stop()
        self.srv.server_close()
        self.http.join(5)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            data = json.dumps(body) if body is not None else None
            h = dict(headers or {})
            if data is not None or method == "POST":
                h.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=data if data is not None else
                         (b"" if method == "POST" else None), headers=h)
            resp = conn.getresponse()
            out = resp.read()
            return resp.status, (json.loads(out) if out else None)
        finally:
            conn.close()

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def as_node(self, node, user=OWNER, tags=()):
        self.whois.identity = Identity(user, node, "x.example.ts.net", tuple(tags))

    def audit_lines(self):
        out = []
        d = self.config.audit_dir
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name)) as f:
                out += [json.loads(l) for l in f]
        return out


class CommonTests(Base):
    """Run in both modes."""

    def test_every_read_route_answers(self):
        for path in READ_PATHS:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 200, (path, body))
        status, _ = self.get("/v1/stream")               # no upgrade headers: refused, but routed
        self.assertEqual(status, 400)

    def test_state_says_the_mode(self):
        status, st = self.get("/v1/state")
        self.assertEqual((status, st["read_only"]), (200, self.READ_ONLY))

    def test_peers_reach_health_only(self):
        self.as_node(PEER, "tagged-devices", ("tag:agent-server",))
        self.assertEqual(self.get("/health")[0], 200)
        for path in READ_PATHS + ["/v1/pending"]:
            with self.subTest(path=path):
                self.assertEqual(self.get(path), (403, {"error": "forbidden"}))
        for method, path, body in WRITE_CALLS:
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, body), (403, {"error": "forbidden"}))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.runner.calls, [])

    def test_strangers_refused(self):
        for node, user, tags in (("nOTHER1CNTRL", OWNER, ()), (MAC, "someone@example.com", ()),
                                 (MAC, OWNER, ("tag:x",)), (SELF, OWNER, ())):
            self.as_node(node, user, tags)
            for path in ("/v1/state", "/v1/search?q=zebra", "/v1/transcripts/" + SID):
                with self.subTest(node=node, user=user, path=path):
                    self.assertEqual(self.get(path)[0], 403)

    # ---------------------------------------------------------------- search and transcripts
    def test_search_hits_filters_and_cursor(self):
        status, body = self.get("/v1/search?q=zebra&limit=2")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["total"], len(body["hits"]), body["next_cursor"]), (3, 2, "2"))
        self.assertEqual({h["department"] for h in body["hits"]}, {"workshop"})
        self.assertEqual(body["hits"][0]["session_id"], SID)
        status, body = self.get("/v1/search?q=zebra&limit=2&cursor=2")
        self.assertEqual((len(body["hits"]), body["next_cursor"]), (1, None))
        status, body = self.get("/v1/search?q=zebra&department=research")
        self.assertEqual(body["total"], 0)
        status, body = self.get("/v1/search?q=zebra&session=%s&role=user&from=2026-12-17&to=2026-12-18" % SID)
        self.assertEqual((status, body["total"]), (200, 3), body)

    def test_search_bad_parameters(self):
        self.assertEqual(self.get("/v1/search?q=zebra&cursor=x"), (400, {"error": "bad request", "field": "cursor"}))
        self.assertEqual(self.get("/v1/search?q=zebra&from=yesterday")[1]["field"], "from")
        self.assertEqual(self.get("/v1/search?q=zebra&to=nope")[1]["field"], "to")
        self.assertEqual(self.get("/v1/search?q=zebra&role=system")[1]["field"], "role")
        self.assertEqual(self.get("/v1/search?q=zebra&session=../x")[1]["field"], "session")

    def test_search_secret_never_returned_and_rate_limited_per_device(self):
        status, body = self.get("/v1/search?q=GITLAB_TOKEN")
        self.assertNotIn("abcdefgh12345678", json.dumps(body))
        for _ in range(4):                                # limit 5 a minute in this test
            self.get("/v1/search?q=zebra")
        status, body = self.get("/v1/search?q=zebra")
        self.assertEqual((status, body["error"]), (429, "rate_limited"))
        self.as_node(IPHONE)                              # another device has its own budget
        self.assertEqual(self.get("/v1/search?q=zebra")[0], 200)

    def test_search_logs_counts_not_queries(self):
        self.get("/v1/search?q=zebraquerytext")
        self.assertNotIn("zebraquerytext", json.dumps(self.audit_lines()))
        with open(os.path.join(self.config.state_dir, "search", "query-counts.json")) as f:
            counts = f.read()
        self.assertNotIn("zebraquerytext", counts)
        self.assertIn("Mac", counts)

    def test_transcript_open_is_audited_first(self):
        status, body = self.get("/v1/transcripts/" + SID)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["messages"]), 4)
        self.assertNotIn("abcdefgh12345678", json.dumps(body))
        opened = [l for l in self.audit_lines() if l.get("action") == "transcript_open"]
        self.assertEqual([(l["result"], l["device"], l["department_id"]) for l in opened],
                         [("opened", "Mac", "workshop")])

    def test_transcript_older_than_retention_is_410(self):
        status, body = self.get("/v1/transcripts/" + OLD_SID)
        self.assertEqual((status, body["error"]), (410, "older_than_retention"))
        self.assertEqual(self.get("/v1/transcripts/cccccccc-0000")[0], 404)
        self.assertEqual(self.get("/v1/transcripts/" + urllib.parse.quote("../etc", safe=""))[0], 400)
        results = [l["result"] for l in self.audit_lines() if l.get("action") == "transcript_open"]
        self.assertEqual(results, ["not_available", "not_found"])

    # ---------------------------------------------------------------- W2
    def test_jobs_get_departments_and_session_crons(self):
        status, body = self.get("/v1/jobs")
        jobs = {j["label"]: j for j in body["jobs"]}
        self.assertEqual(jobs["sensitive-morning"]["department_id"], "sensitive")
        self.assertEqual(jobs["sensitive-morning"]["duplicate_runs"], 0)
        self.assertEqual((jobs["coordinator-check"]["kind"], jobs["coordinator-check"]["expires_at"]),
                         ("session-cron", NOW + 3600))
        st = self.get("/v1/state")[1]
        self.assertEqual({d["id"]: d["jobs"] for d in st["departments"]}["sensitive"], 1)

    def test_session_cron_expiry_alerts(self):
        self.rt.tick_once()
        alerts = self.get("/v1/alerts")[1]["alerts"]
        self.assertIn(("cron_expiring", "coordinator-check"), {(a["kind"], a["subject"]) for a in alerts})

    def test_usage_floor_sets_pause_and_banner(self):
        st = self.get("/v1/usage")[1]
        self.assertEqual((st["paused"], st["pause"]), (False, None))
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 19, "weekly_pct": 91, "source": "manual"}))
        self.rt.tick_once()                               # the watcher writes the flag
        st = self.get("/v1/usage")[1]
        self.assertTrue(st["paused"])
        self.assertIn("weekly 91%", st["pause"]["reason"])
        self.assertEqual(st["pause"]["floors"], ["weekly"])
        state = self.get("/v1/state")[1]
        self.assertTrue(state["paused"])
        banners = {s["terminal_id"]: s["paused_banner"] for s in state["sessions"]}
        self.assertTrue(banners["term_aaa2"])             # an agent session
        self.assertFalse(banners["term_aaa3"])            # a plain shell
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 30, "five_hour_pct": 19, "weekly_pct": 40, "source": "manual"}))
        self.rt.tick_once()
        self.assertFalse(self.get("/v1/usage")[1]["paused"])

    def test_peer_down_after_five_minutes(self):
        self.assertEqual(self.peer.urls[0], PEER_URL)
        self.peer.up = False
        self.rt.poll_peers()
        self.assertEqual(self.get("/v1/state")[1]["peers"][0]["status"], "unreachable")
        self.clock.t += 301
        self.rt.poll_peers()
        self.rt.tick_once()
        st = self.get("/v1/state")[1]
        self.assertEqual((st["peers"][0]["server_id"], st["peers"][0]["status"]), ("mac", "down"))
        self.assertEqual(st["attention"]["servers_down"], 1)
        alerts = self.get("/v1/alerts")[1]["alerts"]
        self.assertIn(("server_down", "mac"), {(a["kind"], a["subject"]) for a in alerts})
        self.peer.up = True
        self.rt.poll_peers()
        self.rt.tick_once()
        self.assertEqual(self.get("/v1/state")[1]["peers"][0]["status"], "up")

    # ---------------------------------------------------------------- shutdown
    def test_stop_leaves_no_threads_or_children(self):
        names = {th.name for th in threading.enumerate()}
        self.assertTrue({"herdr-feed", "console-watcher", "console-journal", "console-search",
                         "console-peers"} <= names, names)
        self.shutdown()
        time.sleep(0.2)
        left = [th.name for th in threading.enumerate()
                if th.ident not in self.before_threads and th.is_alive()]
        self.assertEqual([n for n in left if n.startswith(("console-", "herdr-", "b3-", "sensitive-",
                                                            "lifecycle-"))], [])
        self.assertEqual(children() - self.before_children, set())


class ReadOnlyTest(CommonTests, unittest.TestCase):
    READ_ONLY = True

    def test_no_write_route_exists(self):
        self.assertEqual(write_routes(self.rt.app.router), [])
        self.assertIsNone(self.rt.controller)
        self.assertIsNone(self.rt.lifecycle)
        self.assertIsNone(self.rt.waiting_answerer)
        for method, path, body in WRITE_CALLS:
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, body), (404, {"error": "not found"}))
                # FX1 (SR1 F1): the front door refuses any browser request before routing
                self.assertEqual(self.request(method, path, body, headers={"Origin": "https://x"})[0], 403)
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.runner.calls, [])
        with open(os.path.join(self.config.agents_root, "waiting", "w1.md")) as f:
            self.assertIn("status: open", f.read())

    def test_only_get_routes(self):
        self.assertEqual({m for m, _ in all_routes(self.rt.app.router)}, {"GET"})

    def test_default_config_is_read_only(self):
        cfg = make_config(self.tmp)                       # no read_only key at all
        self.assertTrue(cfg.read_only)


class ReadWriteTest(CommonTests, unittest.TestCase):
    READ_ONLY = False

    def test_write_route_list_is_exact(self):
        self.assertEqual(write_routes(self.rt.app.router), WRITE_ROUTES)

    def test_origin_refused_on_every_write_route(self):
        h = {"Origin": "https://example.com"}
        for method, path, body in WRITE_CALLS:
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, body, headers=h), (403, {"error": "forbidden"}))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.runner.calls, [])

    def test_every_write_route_works(self):
        # input (Tier 1 sends at once), keys and approve (pendings), pending list
        self.assertEqual(self.request(*WRITE_CALLS[0])[0], 200)
        self.assertEqual(self.request(*WRITE_CALLS[1])[0], 202)
        self.assertEqual(self.request(*WRITE_CALLS[2])[0], 202)
        status, body = self.get("/v1/pending")
        self.assertEqual((status, body["total"]), (200, 2))
        self.assertEqual(self.request(*WRITE_CALLS[3])[1]["code"], "no_such_pending")
        # lifecycle start + confirm runs the fake runner
        status, body = self.request("POST", "/v1/departments/ops/start", {})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        status, body = self.request("POST", "/v1/confirm", {"id": p["id"], "hash": p["hash"],
                                                            "typed_name": "Ops"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runner.calls,
                         [(("/home/user/bin/ops-start",), os.path.join(self.config.agents_root, "ops"))])
        self.assertEqual(self.request(*WRITE_CALLS[6])[0], 202)
        self.assertEqual(self.request(*WRITE_CALLS[7])[0], 202)
        # waiting answer
        status, body = self.request(*WRITE_CALLS[8])
        self.assertEqual((status, body["answered"]), (200, True), body)
        self.assertEqual(self.get("/v1/waiting")[1]["total"], 0)
        # ack an alert raised by the watcher
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 19, "weekly_pct": 91, "source": "manual"}))
        self.rt.tick_once()
        aid = next(a["id"] for a in self.get("/v1/alerts")[1]["alerts"] if a["kind"] == "usage_floor")
        status, body = self.request("POST", "/v1/alerts/%s/ack" % urllib.parse.quote(aid, safe=""))
        self.assertEqual((status, body["acknowledged"]), (200, True), body)
        # department_id on the audit lines (A1's filter)
        lines = self.audit_lines()
        for event in ("control", "lifecycle", "waiting", "alert.ack"):
            with self.subTest(event=event):
                ev = [l for l in lines if l.get("event") == event]
                self.assertTrue(ev)
                self.assertTrue(all("department_id" in l for l in ev), ev)
                if event != "alert.ack":                  # a usage alert has no department
                    self.assertTrue(any(l["department_id"] for l in ev), ev)

    def test_pause_blocks_department_start(self):
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 85, "weekly_pct": 20, "source": "manual"}))
        self.rt.tick_once()
        status, body = self.request("POST", "/v1/departments/ops/start", {})
        self.assertEqual((status, body["code"]), (409, "paused"))
        self.assertEqual(self.request("POST", "/v1/departments/ops/stop", {})[0], 202)


if __name__ == "__main__":
    unittest.main()
