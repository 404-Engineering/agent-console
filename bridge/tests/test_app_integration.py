"""Integration test: the real app (app.py + api.py) on 127.0.0.1 port 0.

A fake whois, the fake herdr from fake_herdr.py, and temp folders for everything. No
`~/.config` or `~/.local/state` is touched; nothing but loopback is bound.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import io
import json
import os
import shutil
import signal
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from console_bridge import app as app_mod
from console_bridge import procinfo
from console_bridge.audit import AuditError
from console_bridge.devices import Device, save_devices
from console_bridge.herdr_client import HerdrClient
from console_bridge.readers import jobs as jobs_mod
from console_bridge.server import make_server
from console_bridge.whois import Identity

from tests.fake_herdr import FakeHerdr
from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
NY = ZoneInfo("America/New_York")
NOW_DT = datetime(2026, 12, 18, 10, 0, tzinfo=NY)          # Friday 10:00 local
NOW = NOW_DT.timestamp()
TODAY = "2026-12-18"

DEPARTMENTS = {"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"], "stall_minutes": 30},
    {"id": "research", "name": "Research", "folder": "agents/research", "server_id": "linux",
     "workspaces": ["research"]},
]}

MORNING = jobs_mod.Job(
    label="sensitive-morning", kind="systemd", server_id="linux", department_id="workshop",
    schedule=jobs_mod.Schedule("America/New_York", (jobs_mod.CalendarEntry(
        9, 35, weekdays=frozenset(range(5))),)),
    next_expected_at=datetime(2026, 12, 21, 9, 35, tzinfo=NY))


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, server, title, priority, text, now=None):
        self.sent.append((server, title, priority, text))
        return True


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def children():
    table = procinfo.parse_ps(procinfo.run_ps())
    return {p.pid for p in table.values() if p.ppid == os.getpid() and p.comm != "ps"}


class AppCase(unittest.TestCase):
    """Everything assembled; the HTTP server is running; the feed thread is running."""

    jobs = (MORNING,)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ap1-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        t = self.tmp
        with open(os.path.join(FIX, "herdr", "snapshot.json")) as f:
            snap = json.load(f)
        with open(os.path.join(FIX, "herdr", "permission_bash.txt")) as f:
            perm = f.read()
        self.fh = FakeHerdr(snap, screens={"w2:p1": perm})
        self.addCleanup(self.fh.kill)
        self.config = make_config(
            t, state_dir=os.path.join(t, "state"), agents_root=os.path.join(t, "agents"),
            departments_path=os.path.join(t, "config", "departments.json"),
            notify_path=os.path.join(t, "config", "notify.json"),
            herdr_socket=self.fh.path, herdr_bin=os.path.join(t, "no-herdr"),
            transcripts_root=os.path.join(t, "transcripts"), repos=[], read_only=False)
        save_devices(self.config.devices_path, [Device("Mac", MAC), Device("iPhone", "nIPHONE1CNTRL")], SELF)
        write(self.config.departments_path, json.dumps(DEPARTMENTS))
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 19, "weekly_pct": 25, "source": "manual"}))
        a = self.config.agents_root
        write(os.path.join(a, "workshop", "briefs", "demo-a1-first.md"), "# Brief A1: first\n\nModel: Sonnet\n")
        write(os.path.join(a, "workshop", "briefs", "demo-common.md"), "# Rules for everyone\n")
        write(os.path.join(a, "workshop", "briefs", "demo-rules.md"), "# Rules\n\nKind: reference\n")
        write(os.path.join(a, "waiting", "w1.md"),
              "---\nid: 2026-12-18-workshop-001\nstatus: open\nkind: decision\nfrom: workshop\n"
              "created: 2026-12-18T09:00\noptions: [A, B]\n---\nPick one. token ghp_abcdefghijklmnop12345\nSecond line.\n")
        self.notifier = FakeNotifier()
        self.whois = StubWhois()
        ps_text = "  PID  PPID                  STARTED COMMAND\n"
        self.rt = app_mod.Runtime(
            self.config, whois=self.whois, client=HerdrClient(self.fh.path), notifier=self.notifier,
            clock=lambda: NOW, jobs_source=lambda: (list(self.jobs), None),
            ps_runner=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=ps_text),
            load_probe=lambda: "Godot running", tick_s=3600, watcher_settle_s=0)
        self.before_threads = {th.ident for th in threading.enumerate()}
        self.before_children = children()
        self.rt.start()
        self.srv = make_server(self.rt.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        self.http = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.http.start()
        self.stopped = False
        self.addCleanup(self.shutdown)
        self.wait_for(lambda: len(self.rt.store.sessions()) >= 4)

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
            if data is not None:
                h["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
        finally:
            conn.close()

    def get(self, path):
        return self.request("GET", path)

    def audit_lines(self):
        d = self.config.audit_dir
        out = []
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                with open(os.path.join(d, name)) as f:
                    out += [json.loads(line) for line in f]
        return out


ROUTES = ["/v1/state", "/v1/jobs", "/v1/waiting", "/v1/usage", "/v1/graph", "/v1/graph?finished_24h=1",
          "/v1/kanban", "/v1/alerts", "/v1/alerts?include_resolved=1", "/v1/journal", "/v1/devices"]


class Access(AppCase):
    def test_allowed_device_gets_200_on_every_route(self):
        for path in ROUTES:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 200, body)
                self.assertIsInstance(body, dict)

    def test_unlisted_device_is_refused_everywhere(self):
        self.whois.identity = Identity(OWNER, "nOTHER1CNTRL", "other.example.ts.net", ())
        for path in ROUTES + ["/v1/journal/" + TODAY, "/health"]:
            with self.subTest(path=path):
                self.assertEqual(self.get(path), (403, {"error": "forbidden"}))
        self.assertEqual(self.request("POST", "/v1/alerts/a:b:c/ack"), (403, {"error": "forbidden"}))

    def test_peer_server_gets_health_only(self):
        self.whois.identity = Identity("tagged-devices", PEER, "peer.example.ts.net", ("tag:agent-server",))
        status, body = self.get("/health")
        self.assertEqual((status, body["ok"]), (200, True))
        for path in ROUTES + ["/v1/journal/" + TODAY, "/v1/whoami"]:
            with self.subTest(path=path):
                self.assertEqual(self.get(path), (403, {"error": "forbidden"}))
        self.assertEqual(self.request("POST", "/v1/alerts/a:b:c/ack"), (403, {"error": "forbidden"}))

    def test_unknown_route_and_method(self):
        self.assertEqual(self.get("/v1/nope")[0], 404)
        self.assertEqual(self.request("DELETE", "/v1/state")[0], 405)
        self.assertEqual(self.request("POST", "/v1/state")[0], 405)
        self.assertEqual(self.get("/v1/alerts/a:b:c/ack")[0], 405)


class State(AppCase):
    def test_shape_and_departments(self):
        self.wait_for(lambda: any(s.state == "blocked_approval" for s in self.rt.derive_sessions()))
        status, st = self.get("/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(set(st), {"generated_at", "bridge", "server", "counter", "workspaces", "sessions",
                                   "departments", "unassigned_sessions", "attention", "problems",
                               "read_only", "paused", "peers"})
        self.assertEqual(st["bridge"]["server_id"], "linux")
        self.assertEqual(st["server"]["herdr_version"], "0.9.5")
        self.assertEqual(st["server"]["protocol"], 22)
        self.assertTrue(st["server"]["reachable"])
        self.assertEqual(st["server"]["load_note"], "Godot running")
        by_term = {s["terminal_id"]: s for s in st["sessions"]}
        self.assertEqual(by_term["term_aaa1"]["department_id"], "workshop")
        self.assertEqual(by_term["term_bbb1"]["department_id"], "research")
        self.assertIsNone(by_term["term_ccc1"]["department_id"])
        self.assertEqual(st["unassigned_sessions"], 1)
        self.assertEqual(by_term["term_bbb1"]["state"], "blocked_approval")
        depts = {d["id"]: d for d in st["departments"]}
        self.assertEqual(depts["research"]["state"], "blocked_approval")
        self.assertEqual(depts["workshop"]["state"], "working")          # worst of working + idle
        self.assertEqual(depts["workshop"]["session_count"], 2)
        self.assertEqual(depts["workshop"]["waiting_count"], 1)
        self.assertEqual(depts["workshop"]["jobs"], 1)
        self.assertEqual({w["workspace_id"]: w["department_id"] for w in st["workspaces"]},
                         {"w1": "workshop", "w2": "research", "w3": None})
        att = st["attention"]
        self.assertEqual(att["needs_approval"], 1)
        self.assertEqual(att["waiting_items"], 1)
        self.assertEqual(att["servers_down"], 0)
        self.assertGreaterEqual(att["total"], 2)

    def test_stall_limit_is_per_department(self):
        by_id = {d.id: d for d in self.rt.departments()}
        self.assertEqual(by_id["workshop"].stall_minutes, 30)

    def test_missing_departments_file_is_reported_not_fatal(self):
        os.unlink(self.config.departments_path)
        status, st = self.get("/v1/state")
        self.assertEqual(status, 200)
        self.assertTrue(any("departments" in p for p in st["problems"]))
        self.assertTrue(all(s["department_id"] is None for s in st["sessions"]))
        write(self.config.departments_path, json.dumps(DEPARTMENTS))      # reloads on change
        status, st = self.get("/v1/state")
        self.assertFalse(any("departments" in p for p in st["problems"]))
        self.assertTrue(any(s["department_id"] for s in st["sessions"]))


class Jobs(AppCase):
    def jobs_body(self):
        status, body = self.get("/v1/jobs")
        self.assertEqual(status, 200)
        return body

    def test_job_shape_and_missed_status(self):
        body = self.jobs_body()
        self.assertEqual(set(body), {"generated_at", "jobs", "problems"})
        j = body["jobs"][0]
        self.assertEqual(set(j), {"id", "label", "server_id", "department_id", "kind", "schedule",
                                  "next_expected_at", "expires_at", "grace_s", "status", "status_detail",
                                  "expected_at", "fires", "duplicate_runs"})
        self.assertEqual((j["id"], j["label"], j["kind"]), ("linux:sensitive-morning", "sensitive-morning", "systemd"))
        self.assertEqual(j["grace_s"], 600.0)
        self.assertIn("09:35", j["schedule"])
        # 10:00 is 25 min after the 09:35 fire and nothing was recorded: missed (plan section 6).
        self.assertEqual(j["status"], "missed")
        self.assertEqual(j["expected_at"], datetime(2026, 12, 18, 9, 35, tzinfo=NY).timestamp())
        self.assertLessEqual(len(j["fires"]), 10)
        self.assertEqual(j["fires"][-1]["status"], "missed")

    def fire_file(self):
        return os.path.join(self.config.state_dir, "jobs", "sensitive-morning.jsonl")

    def test_fire_record_makes_it_ok_or_failed_or_late(self):
        e = datetime(2026, 12, 18, 9, 35, tzinfo=NY)
        line = lambda ev, at, **kw: json.dumps(dict({"v": 1, "event": ev, "run_id": "r1", "at": at.isoformat()}, **kw))
        write(self.fire_file(), line("start", e + timedelta(seconds=3), expected_at=e.isoformat()) + "\n"
              + line("end", e + timedelta(minutes=2), exit_code=0) + "\n")
        self.assertEqual(self.jobs_body()["jobs"][0]["status"], "ok")
        write(self.fire_file(), line("start", e + timedelta(seconds=3), expected_at=e.isoformat()) + "\n"
              + line("end", e + timedelta(minutes=2), exit_code=3) + "\n")
        self.assertEqual(self.jobs_body()["jobs"][0]["status"], "failed")
        write(self.fire_file(), line("start", e + timedelta(minutes=15), expected_at=e.isoformat()) + "\n"
              + line("end", e + timedelta(minutes=17), exit_code=0) + "\n")
        self.assertEqual(self.jobs_body()["jobs"][0]["status"], "late")

    def test_missed_alert_then_late_resolves_quietly_with_note(self):
        self.rt.tick_once()
        status, body = self.get("/v1/alerts")
        kinds = [(a["kind"], a["subject"]) for a in body["alerts"]]
        self.assertIn(("missed_job", "sensitive-morning"), kinds)
        e = datetime(2026, 12, 18, 9, 35, tzinfo=NY)
        write(self.fire_file(), json.dumps({"v": 1, "event": "start", "run_id": "r", "at": (e + timedelta(minutes=14)).isoformat(),
                                            "expected_at": e.isoformat()}) + "\n"
              + json.dumps({"v": 1, "event": "end", "run_id": "r", "at": (e + timedelta(minutes=16)).isoformat(),
                            "exit_code": 0}) + "\n")
        self.rt.tick_once()
        status, body = self.get("/v1/alerts?include_resolved=1")
        a = [x for x in body["alerts"] if x["kind"] == "missed_job"][0]
        self.assertFalse(a["open"])
        self.assertEqual(a["resolution_note"], "ran late")
        self.assertEqual(body["open_count"], 0)

    def test_job_source_failure_holds_alerts_open(self):
        self.rt.tick_once()
        self.assertEqual(len(self.rt.alert_store.open_alerts(kind="missed_job")), 1)
        self.rt._cache.pop("jobs", None)
        self.rt._jobs_source = lambda: ([], "systemd timers unreadable: boom")
        self.rt.tick_once()
        self.assertEqual(len(self.rt.alert_store.open_alerts(kind="missed_job")), 1)

    def test_no_jobs(self):
        self.rt._cache.pop("jobs", None)
        self.rt._jobs_source = lambda: ([], None)
        self.assertEqual(self.jobs_body()["jobs"], [])


class SmallRoutes(AppCase):
    def test_usage(self):
        status, u = self.get("/v1/usage")
        self.assertEqual(status, 200)
        self.assertEqual((u["state"], u["five_hour_pct"], u["weekly_pct"]), ("ok", 19.0, 25.0))
        self.assertEqual(u["at_floor"], [])
        self.assertFalse(u["pause_flag"])
        self.assertEqual(u["floors"], {"weekly_pct": 85.0, "five_hour_pct": 80.0})

    def test_usage_floor_raises_an_alert(self):
        write(os.path.join(self.config.state_dir, "usage.json"),
              json.dumps({"time": NOW - 60, "five_hour_pct": 91, "weekly_pct": 25, "source": "manual"}))
        status, u = self.get("/v1/usage")
        self.assertEqual((u["at_floor"], u["pause_recommended"]), (["five_hour"], True))
        self.rt.tick_once()
        self.assertTrue(any(a["kind"] == "usage_floor" for a in self.get("/v1/alerts")[1]["alerts"]))
        self.assertTrue(self.notifier.sent)                       # settle 0: pushed on this tick

    def test_usage_no_source(self):
        os.unlink(os.path.join(self.config.state_dir, "usage.json"))
        status, u = self.get("/v1/usage")
        self.assertEqual((status, u["state"]), (200, "no_source"))
        self.assertIsNone(u["five_hour_pct"])

    def test_waiting_items_hide_secret_lines(self):
        status, w = self.get("/v1/waiting")
        self.assertEqual((status, w["total"]), (200, 1))
        item = w["items"][0]
        self.assertEqual((item["id"], item["kind"], item["from"], item["options"]),
                         ("2026-12-18-workshop-001", "decision", "workshop", ["A", "B"]))
        self.assertNotIn("ghp_", item["body"])
        self.assertIn("[line hidden]", item["body"])
        self.assertIn("Second line.", item["body"])

    def test_kanban_filters_and_leaves_out_reference_briefs(self):
        status, k = self.get("/v1/kanban")
        self.assertEqual(status, 200)
        names = [c["name"] for col in k["columns"] for c in col["cards"]]
        self.assertEqual(names, ["demo-a1-first"])
        self.assertEqual([c["name"] for c in k["columns"]], ["Brief written", "Running", "Waiting on you",
                                                              "Done", "Committed or pushed"])
        self.assertEqual(self.get("/v1/kanban?department=nope")[1]["total"], 0)
        self.assertEqual(self.get("/v1/kanban?department=workshop")[1]["total"], 1)
        self.assertEqual(self.get("/v1/kanban?project=")[1]["total"], 1)

    def test_graph_has_coordinator_departments_and_sessions(self):
        status, g = self.get("/v1/graph")
        self.assertEqual(status, 200)
        ids = {n["id"] for n in g["nodes"]}
        self.assertIn("coordinator", ids)
        self.assertIn("dept:workshop", ids)
        self.assertIn("session:linux:term_aaa1", ids)
        self.assertIn("server:linux", ids)
        job = [n for n in g["nodes"] if n["id"] == "job:linux:sensitive-morning"][0]
        self.assertEqual((job["kind"], job["job_kind"]), ("job", "systemd"))
        self.assertFalse(g["finished_24h"])
        self.assertTrue(self.get("/v1/graph?finished_24h=1")[1]["finished_24h"])
        self.assertEqual(self.get("/v1/graph?finished_24h=maybe")[0], 400)

    def test_devices_are_names_and_last_seen_only(self):
        self.get("/v1/state")
        status, d = self.request("GET", "/v1/devices")
        self.assertEqual(status, 200)
        self.assertEqual([x["name"] for x in d["devices"]], sorted(["Mac", "iPhone"]))
        for x in d["devices"]:
            self.assertEqual(set(x), {"name", "last_seen"})
        seen = {x["name"]: x["last_seen"] for x in d["devices"]}
        self.assertEqual(seen["Mac"], NOW)
        self.assertIsNone(seen["iPhone"])
        raw = json.dumps(d)
        for node in (MAC, "nIPHONE1CNTRL", SELF, PEER):
            self.assertNotIn(node, raw)

    def test_bad_query_values_are_400_with_the_field(self):
        self.assertEqual(self.get("/v1/alerts?limit=0"), (400, {"error": "bad request", "field": "limit"}))
        self.assertEqual(self.get("/v1/alerts?limit=abc")[0], 400)
        self.assertEqual(self.get("/v1/alerts?limit=201")[0], 400)
        self.assertEqual(self.get("/v1/alerts?offset=-1")[0], 400)
        self.assertEqual(self.get("/v1/alerts?include_resolved=x")[1]["field"], "include_resolved")


class Alerts(AppCase):
    def open_one(self, kind="stalled", subject="term_aaa1", severity="normal"):
        self.rt.alert_store.open("linux", kind, subject, severity, NOW - 100, "text", "workshop")
        return "linux:%s:%s" % (kind, subject)

    def test_paging_and_order(self):
        for i in range(5):
            self.rt.alert_store.open("linux", "stalled", "t%d" % i, "normal", NOW - 100 + i, "x")
        self.rt.alert_store.open("linux", "gone", "tg", "urgent", NOW - 500, "x")
        status, body = self.get("/v1/alerts?limit=2")
        self.assertEqual((body["total"], body["limit"], len(body["alerts"])), (6, 2, 2))
        self.assertEqual(body["alerts"][0]["kind"], "gone")               # urgent first
        status, page2 = self.get("/v1/alerts?limit=2&offset=2")
        self.assertEqual(len(page2["alerts"]), 2)
        self.assertNotEqual(body["alerts"][1]["id"], page2["alerts"][0]["id"])

    def test_ack_writes_audit_line_before_acting(self):
        key = self.open_one()
        order = []
        real_append, real_ack = self.rt.app.audit.append, self.rt.alert_store.acknowledge

        def spy_append(rec):
            if rec.get("event") == "alert.ack":
                order.append(("audit", self.rt.alert_store.get(("linux", "stalled", "term_aaa1")).acknowledged_by))
            return real_append(rec)

        def spy_ack(k, by):
            order.append(("ack", by))
            return real_ack(k, by)
        self.rt.app.audit.append = spy_append
        self.rt.alert_store.acknowledge = spy_ack
        status, body = self.request("POST", "/v1/alerts/%s/ack" % key)
        self.assertEqual(status, 200, body)
        self.assertEqual(order, [("audit", None), ("ack", "Mac")])         # audit first, still unacked then
        self.assertTrue(body["acknowledged"])
        self.assertFalse(body["already"])
        self.assertEqual(body["alert"]["acknowledged_by"], "Mac")
        line = [r for r in self.audit_lines() if r.get("event") == "alert.ack"][0]
        self.assertEqual((line["device"], line["alert"], line["action"]), ("Mac", key, "alert_ack"))
        self.assertEqual(self.rt.alert_store.get(("linux", "stalled", "term_aaa1")).acknowledged_by, "Mac")

    def test_ack_again_is_idempotent_and_keeps_first_device(self):
        key = self.open_one()
        self.request("POST", "/v1/alerts/%s/ack" % key)
        self.whois.identity = Identity(OWNER, "nIPHONE1CNTRL", "iphone.example.ts.net", ())
        status, body = self.request("POST", "/v1/alerts/%s/ack" % key)
        self.assertEqual((status, body["already"], body["alert"]["acknowledged_by"]), (200, True, "Mac"))
        acks = [r for r in self.audit_lines() if r.get("event") == "alert.ack"]
        self.assertEqual(len(acks), 1)

    def test_ack_key_with_slash_is_percent_encoded(self):
        self.rt.alert_store.open("linux", "missed_job", "a/b c", "urgent", NOW - 5, "x")
        status, body = self.request("POST", "/v1/alerts/linux:missed_job:a%2Fb%20c/ack")
        self.assertEqual(status, 200, body)

    def test_ack_unknown_resolved_and_malformed(self):
        self.assertEqual(self.request("POST", "/v1/alerts/linux:stalled:nope/ack"), (404, {"error": "not found"}))
        self.assertEqual(self.request("POST", "/v1/alerts/nonsense/ack")[1], {"error": "bad request", "field": "key"})
        key = self.open_one()
        self.rt.alert_store.resolve(("linux", "stalled", "term_aaa1"), NOW)
        self.assertEqual(self.request("POST", "/v1/alerts/%s/ack" % key), (409, {"error": "not open"}))

    def test_ack_refused_with_origin_header(self):
        key = self.open_one()
        status, body = self.request("POST", "/v1/alerts/%s/ack" % key, headers={"Origin": "https://evil.example"})
        self.assertEqual((status, body), (403, {"error": "forbidden"}))
        self.assertIsNone(self.rt.alert_store.get(("linux", "stalled", "term_aaa1")).acknowledged_by)

    def test_ack_does_nothing_when_the_audit_line_cannot_be_written(self):
        key = self.open_one()
        real = self.rt.app.audit.append

        def failing(rec):
            if rec.get("event") == "alert.ack":
                raise AuditError("disk full")
            return real(rec)
        self.rt.app.audit.append = failing
        status, body = self.request("POST", "/v1/alerts/%s/ack" % key)
        self.assertEqual((status, body), (503, {"error": "unavailable"}))
        self.assertIsNone(self.rt.alert_store.get(("linux", "stalled", "term_aaa1")).acknowledged_by)


class Journal(AppCase):
    def test_list_today_builds_on_demand_and_past_days_are_read(self):
        # FX1 (SR1 F6): today is always listed; GET builds it in memory and writes nothing
        status, lst = self.get("/v1/journal")
        self.assertEqual((status, lst["days"], lst["today"], lst["total"]), (200, [TODAY], TODAY, 1))
        status, day = self.get("/v1/journal/" + TODAY)
        self.assertEqual(status, 200)
        self.assertEqual((day["date"], day["today"]), (TODAY, True))
        self.assertIn("# Journal, 2026-12-18", day["markdown"])
        self.assertFalse(os.path.exists(os.path.join(self.rt.journal_dir, TODAY + ".md")))
        self.assertEqual(self.get("/v1/journal")[1]["days"], [TODAY])
        # a stored past day is returned as stored
        write(os.path.join(self.rt.journal_dir, "2026-12-10.md"), "# Journal, 2026-12-10\n\nstored\n")
        status, past = self.get("/v1/journal/2026-12-10")
        self.assertEqual((status, past["today"], "stored" in past["markdown"]), (200, False, True))
        self.assertEqual(self.get("/v1/journal")[1]["days"], [TODAY, "2026-12-10"])
        self.assertEqual(self.get("/v1/journal?limit=1")[1]["days"], [TODAY])

    def test_today_get_is_cached_and_never_writes(self):
        # FX1 (SR1 F6): a loop of GETs costs one build a minute and no disk write
        from unittest import mock
        real = app_mod.journal.render_day
        with mock.patch.object(app_mod.journal, "render_day", side_effect=real) as render, \
                mock.patch.object(app_mod.journal, "_atomic_write") as write_page:
            for _ in range(5):
                self.assertEqual(self.get("/v1/journal/" + TODAY)[0], 200)
            self.assertEqual(render.call_count, 1)
            write_page.assert_not_called()
            with mock.patch.object(app_mod, "JOURNAL_CACHE_S", 0.0):
                self.assertEqual(self.get("/v1/journal/" + TODAY)[0], 200)
            self.assertEqual(render.call_count, 2)
            write_page.assert_not_called()
        # the scheduled run stores the page, and the next GET sees a fresh build
        self.rt.build_journal(TODAY)
        self.assertTrue(os.path.exists(os.path.join(self.rt.journal_dir, TODAY + ".md")))
        self.assertIsNone(self.rt._cache.get("journal-today"))

    def test_missing_and_bad_dates(self):
        self.assertEqual(self.get("/v1/journal/2026-01-01"), (404, {"error": "not found"}))
        for bad in ("today", "2026-13-01", "2026-1-1", "..%2F..%2Fetc", "20261218"):
            with self.subTest(bad=bad):
                self.assertEqual(self.get("/v1/journal/" + bad), (400, {"error": "bad request", "field": "date"}))

    def test_schedule_is_2355_local(self):
        t = self.rt.next_journal_time(NOW)
        self.assertEqual(datetime.fromtimestamp(t, NY), datetime(2026, 12, 18, 23, 55, tzinfo=NY))
        later = datetime(2026, 12, 18, 23, 56, tzinfo=NY).timestamp()
        self.assertEqual(datetime.fromtimestamp(self.rt.next_journal_time(later), NY),
                         datetime(2026, 12, 19, 23, 55, tzinfo=NY))


class Shutdown(AppCase):
    def test_stop_leaves_no_threads_or_children(self):
        self.get("/v1/state")
        mine = {"herdr-feed", "console-watcher", "console-journal"}
        self.assertTrue(mine <= {th.name for th in threading.enumerate()})
        self.shutdown()
        time.sleep(0.2)
        left = [th.name for th in threading.enumerate()
                if th.ident not in self.before_threads and th.is_alive() and th.name != "MainThread"]
        self.assertEqual([n for n in left if n in mine or n.startswith(("b3-", "console-"))], [])
        self.assertEqual(children() - self.before_children, set())

    def test_stop_twice_is_fine(self):
        self.rt.stop()
        self.rt.stop()


class Serve(unittest.TestCase):
    def test_run_serve_stops_cleanly_on_sigterm(self):
        tmp = tempfile.mkdtemp(prefix="ap1-serve-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fh = FakeHerdr({"version": "0.9.5", "protocol": 22, "workspaces": [], "tabs": [], "panes": [],
                        "layouts": [], "agents": []})
        self.addCleanup(fh.kill)
        config = make_config(tmp, state_dir=os.path.join(tmp, "state"), agents_root=os.path.join(tmp, "agents"),
                             departments_path=os.path.join(tmp, "d.json"), notify_path=os.path.join(tmp, "n.json"),
                             herdr_socket=fh.path, transcripts_root=os.path.join(tmp, "t"))
        listening = threading.Event()

        class Out(io.StringIO):
            def write(self, s):
                r = super().write(s)
                if "listening" in s:
                    listening.set()
                return r
        out = Out()
        made = {}

        def factory(cfg):
            made["rt"] = app_mod.Runtime(cfg, whois=StubWhois(), client=HerdrClient(fh.path), tick_s=3600)
            return made["rt"]

        threading.Thread(target=lambda: (listening.wait(10), signal.raise_signal(signal.SIGTERM)),
                         daemon=True).start()
        before = {th.ident for th in threading.enumerate()}
        code = app_mod.run_serve(
            config, out, runtime_factory=factory,
            make_server_fn=lambda a: make_server(a, host="127.0.0.1", port=0, allow_loopback_for_tests=True))
        self.assertEqual(code, 0)
        self.assertIn("listening on http://127.0.0.1:", out.getvalue())
        time.sleep(0.2)
        names = [th.name for th in threading.enumerate() if th.ident not in before]
        self.assertEqual([n for n in names if n.startswith(("herdr-", "console-"))], [])


if __name__ == "__main__":
    unittest.main()
