import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timezone

from console_bridge import flow as flow_mod
from console_bridge import streaming
from console_bridge import websocket as w
from console_bridge.flow import FlowTracker, RateWindow
from console_bridge.readers import jobs as jobs_mod
from console_bridge.readers.waiting import WaitingItem
from console_bridge.spawns import SpawnRecord, SpawnSet

from tests import test_ap2_integration as ap2
from tests import test_streaming as st

NOW = 1797606000.0


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


T0 = NOW - 600


def item(iid="i1", dept="workshop", session=None):
    return WaitingItem(id=iid, status="open", kind="question", from_dept=dept,
                       created=datetime(2026, 12, 18, 9, 0), body="SECRET BODY TEXT",
                       session=session)


def spawn_set(child="fl1", ts=NOW - 10, parent="coordinator", parent_session=None):
    return {"workshop": SpawnSet(records=[SpawnRecord(
        child_id=child, ts=ts, parent=parent, parent_session=parent_session,
        brief="briefs/x.md", machine="linux")])}


def sent(ts=iso(T0), tid="term_aaa1", text="SECRET INPUT TEXT", pending="p1"):
    return {"event": "control", "result": "sent", "action": "text", "server": "linux",
            "terminal_id": tid, "text": text, "ts": ts, "pending_id": pending}


def answered(item_id="i1", dept="workshop", ts=iso(T0 + 300)):
    return [{"event": "waiting", "action": "waiting_answer", "result": "answering", "item": item_id,
             "from_dept": dept, "answer": "SECRET ANSWER", "ts": ts},
            {"event": "waiting", "action": "waiting_answer", "result": "answered", "item": item_id,
             "answer": "SECRET ANSWER", "ts": ts}]


class Row:
    def __init__(self, job, fires):
        self.job, self.fires = job, fires


def job_row(started, dept="sensitive"):
    job = jobs_mod.Job(label="sensitive-morning", kind="systemd", server_id="linux",
                       department_id=dept, schedule=None, next_expected_at=None)
    fire = jobs_mod.Fire(None, None, datetime.fromtimestamp(started, timezone.utc), None, None)
    return Row(job, [fire])


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.t = FlowTracker(clock=self.clock, local_server_id="linux")

    def prime(self):
        self.t.observe_spawns({})
        self.t.observe_audit([])
        self.t.observe_waiting([])
        self.t.observe_jobs([])

    def test_spawn_detected_once(self):
        self.prime()
        for _ in range(3):
            self.t.observe_spawns(spawn_set())
        evs = self.t.events()
        self.assertEqual(len(evs), 1)
        e = evs[0]
        self.assertEqual((e["type"], e["kind"], e["source"], e["from"]), ("flow", "spawn", "spawns", "coordinator"))
        self.assertEqual(e["to"], "engineer:fl1:%d" % int(NOW - 10))
        self.assertEqual(e["at"], NOW - 10)

    def test_spawn_from_session_or_department(self):
        self.prime()
        self.t.observe_spawns(spawn_set("a", parent="p1", parent_session="s1"),
                              lambda r: "session:linux:term_aaa1")
        self.t.observe_spawns({**spawn_set("a", parent="p1"), "ops": SpawnSet([SpawnRecord("b", NOW - 5)])},
                              lambda r: None)
        by = {e["to"].split(":")[1]: e["from"] for e in self.t.events()}
        self.assertEqual(by["a"], "session:linux:term_aaa1")
        self.assertEqual(by["b"], "dept:ops")

    def test_input_detected_once(self):
        self.prime()
        for _ in range(3):
            self.t.observe_audit([sent()])
        evs = self.t.events()
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["from"], evs[0]["to"], evs[0]["kind"], evs[0]["source"]),
                         ("owner", "session:linux:term_aaa1", "input", "audit"))
        self.assertEqual(evs[0]["at"], float(T0))

    def test_only_sent_lines_count(self):
        self.prime()
        self.t.observe_audit([dict(sent(), result="refused"), dict(sent(), result="sending")])
        self.assertEqual(self.t.events(), [])

    def test_two_identical_sends_are_two_events(self):
        self.prime()
        self.t.observe_audit([sent(), sent()])
        self.assertEqual(len(self.t.events()), 2)
        self.t.observe_audit([sent(), sent()])
        self.assertEqual(len(self.t.events()), 2)

    def test_waiting_new_detected_once(self):
        self.prime()
        for _ in range(3):
            self.t.observe_waiting([item()])
        evs = self.t.events()
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["from"], evs[0]["to"], evs[0]["kind"], evs[0]["source"]),
                         ("dept:workshop", "owner", "waiting_new", "waiting"))
        self.t.observe_waiting([item(), item("i2", session="mac/term_x"), item("i3", session="term_y")])
        froms = {e["from"] for e in self.t.events()}
        self.assertEqual(froms, {"dept:workshop", "session:mac:term_x", "session:linux:term_y"})

    def test_waiting_answer_detected_once(self):
        self.prime()
        for _ in range(3):
            self.t.observe_audit(answered())
        evs = self.t.events()
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["from"], evs[0]["to"], evs[0]["kind"], evs[0]["source"]),
                         ("owner", "dept:workshop", "waiting_answer", "audit"))

    def test_job_fire_detected_once(self):
        self.prime()
        for _ in range(3):
            self.t.observe_jobs([job_row(NOW - 30)])
        evs = self.t.events()
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["from"], evs[0]["to"], evs[0]["kind"], evs[0]["source"]),
                         ("job:linux:sensitive-morning", "dept:sensitive", "job_fire", "jobs"))
        self.t.observe_jobs([job_row(NOW - 30, dept=None), job_row(NOW - 20, dept=None)])
        self.assertEqual(len(self.t.events()), 1)        # no department: no target, no event

    def test_no_replay_on_restart(self):
        def feed(t):
            t.observe_spawns(spawn_set())
            t.observe_audit([sent()] + answered())
            t.observe_waiting([item()])
            t.observe_jobs([job_row(NOW - 30)])
        feed(self.t)
        feed(self.t)
        self.assertEqual(self.t.events(), [])
        fresh = FlowTracker(clock=self.clock, local_server_id="linux")
        feed(fresh)
        feed(fresh)
        self.assertEqual(fresh.events(), [])

    def test_each_kind_arrives_after_priming(self):
        self.prime()
        self.t.observe_spawns(spawn_set())
        self.t.observe_audit([sent()] + answered())
        self.t.observe_waiting([item()])
        self.t.observe_jobs([job_row(NOW - 30)])
        self.assertEqual({e["kind"] for e in self.t.events()}, set(flow_mod.KINDS))

    def test_hour_cap(self):
        self.prime()
        self.t.observe_audit([sent(ts=iso(T0))])
        at = self.t.events()[0]["at"]
        self.clock.t = at + 3599
        self.assertEqual(len(self.t.events()), 1)
        self.clock.t = at + 3601
        self.assertEqual(self.t.events(), [])
        # an event already older than an hour is not added at all
        self.t.observe_audit([sent(ts=iso(T0)), sent(ts=iso(NOW - 7200), pending="p2")])
        self.assertEqual(self.t.events(), [])

    def test_count_cap(self):
        self.prime()
        self.t.observe_waiting([item("i%d" % n) for n in range(flow_mod.MAX_EVENTS + 50)])
        evs = self.t.events()
        self.assertEqual(len(evs), flow_mod.MAX_EVENTS)
        ids = {e["id"] for e in evs}
        self.assertIn("waiting:i%d" % (flow_mod.MAX_EVENTS + 49), ids)
        self.assertNotIn("waiting:i0", ids)

    def test_since_filter(self):
        self.prime()
        self.t.observe_audit([sent(ts=iso(T0), pending="a"),
                              sent(ts=iso(T0 + 10), pending="b")])
        t0 = float(T0)
        self.assertEqual(len(self.t.events()), 2)
        self.assertEqual(len(self.t.events(since=t0)), 1)
        self.assertEqual(len(self.t.events(since=t0 + 10)), 0)
        self.assertEqual(len(self.t.events(since=t0 - 1)), 2)

    def test_limit(self):
        self.prime()
        self.t.observe_waiting([item("i%d" % n) for n in range(30)])
        self.assertEqual(len(self.t.events(limit=5)), 5)

    def test_no_text_anywhere(self):
        self.prime()
        self.t.observe_spawns(spawn_set())
        self.t.observe_audit([sent()] + answered())
        self.t.observe_waiting([item()])
        self.t.observe_jobs([job_row(NOW - 30)])
        evs = self.t.events()
        self.assertEqual(len(evs), 5)
        for e in evs:
            self.assertEqual(set(e), set(flow_mod._FIELDS))
        blob = json.dumps(evs)
        for word in ("SECRET", "briefs/x.md"):
            self.assertNotIn(word, blob)

    def test_since_seq(self):
        self.prime()
        evs, cur = self.t.since_seq(self.t.seq)
        self.assertEqual((evs, cur), ([], 0))
        self.t.observe_waiting([item()])
        evs, cur2 = self.t.since_seq(cur)
        self.assertEqual((len(evs), cur2), (1, 1))
        self.assertEqual(self.t.since_seq(cur2)[0], [])

    def test_audit_tail_reader(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "2026-11.jsonl"), "w") as f:
                f.write(json.dumps(sent(pending="a")) + "\nnot json\n")
            with open(os.path.join(d, "2026-12.jsonl"), "w") as f:
                f.write(json.dumps(sent(pending="b")) + "\n")
            recs = flow_mod.read_audit_tail(d, datetime(2026, 12, 18, tzinfo=timezone.utc))
            self.assertEqual([r["pending_id"] for r in recs], ["a", "b"])
            self.assertEqual(flow_mod.read_audit_tail(os.path.join(d, "nope"),
                                                      datetime(2026, 1, 5, tzinfo=timezone.utc)), [])

    def test_rate_window(self):
        r = RateWindow(3)
        self.assertEqual([r.allow(10.0) for _ in range(5)], [True, True, True, False, False])
        self.assertTrue(r.allow(11.0))


class FakeWS:
    closed = False

    def __init__(self, refuse_droppable=False):
        self.sent = []
        self.refuse_droppable = refuse_droppable

    def send_text(self, text, droppable=False):
        if droppable and self.refuse_droppable:
            return False
        self.sent.append((json.loads(text), droppable))
        return True


class FakeHub:
    def __init__(self, flow):
        self.flow = flow
        self.clock = lambda: 100.0


class SessionSendTests(unittest.TestCase):
    def make(self, ws):
        self.flow = FlowTracker(clock=Clock())
        self.flow.observe_waiting([])
        return streaming.StreamSession(FakeHub(self.flow), ws, None, ("127.0.0.1", 1))

    def test_flow_is_droppable_and_versioned(self):
        ws = FakeWS()
        s = self.make(ws)
        self.flow.observe_waiting([item()])
        s.send_flow(1.0)
        self.assertEqual(len(ws.sent), 1)
        msg, droppable = ws.sent[0]
        self.assertTrue(droppable)
        self.assertEqual(msg["v"], 1)
        self.assertEqual(msg["type"], "flow")

    def test_no_replay_of_old_events_to_a_new_socket(self):
        self.flow = FlowTracker(clock=Clock())
        self.flow.observe_waiting([])
        self.flow.observe_waiting([item()])
        ws = FakeWS()
        s = streaming.StreamSession(FakeHub(self.flow), ws, None, ("127.0.0.1", 1))
        s.send_flow(1.0)
        self.assertEqual(ws.sent, [])

    def test_dropped_when_backed_up_and_not_retried(self):
        ws = FakeWS(refuse_droppable=True)
        s = self.make(ws)
        self.flow.observe_waiting([item()])
        s.send_flow(1.0)
        self.assertEqual(ws.sent, [])
        ws.refuse_droppable = False
        s.send_flow(2.0)
        self.assertEqual(ws.sent, [])           # dropped for good; GET /v1/flow backfills

    def test_twenty_a_second(self):
        ws = FakeWS()
        s = self.make(ws)
        self.flow.observe_waiting([item("i%d" % n) for n in range(50)])
        s.send_flow(1.0)
        self.assertEqual(len(ws.sent), 20)
        self.flow.observe_waiting([item("i%d" % n) for n in range(50)] + [item("late")])
        s.send_flow(1.5)
        self.assertEqual(len(ws.sent), 20)        # over the rate: dropped, not queued
        self.flow.observe_waiting([item("i%d" % n) for n in range(50)] + [item("late"), item("later")])
        s.send_flow(2.5)
        self.assertEqual([m["id"] for m, _ in ws.sent[20:]], ["waiting:later"])

    def test_no_flow_tracker(self):
        ws = FakeWS()
        s = streaming.StreamSession(FakeHub(None), ws, None, ("127.0.0.1", 1))
        s.send_flow(1.0)
        self.assertEqual(ws.sent, [])


class RealBackpressureTests(unittest.TestCase):
    def test_websocket_refuses_droppable_past_soft_limit(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        ws = w.WebSocket(a, soft_limit=10, hard_limit=10 ** 6)
        self.assertTrue(ws.send_text("x" * 100))
        self.assertFalse(ws.send_text("y", droppable=True))      # flow goes first
        self.assertTrue(ws.send_text("a frame that must not drop"))


class StreamLoopbackTests(st.ServerStreamBase):
    def setUp(self):
        super().setUp()
        self.flow = FlowTracker(local_server_id="linux")
        self.flow.observe_waiting([])
        self.hub.flow = self.flow

    def test_socket_receives_flow(self):
        c, _ = self.open_client()
        self.flow.observe_waiting([item()])
        msg = c.recv_json(type="flow")
        self.assertEqual((msg["v"], msg["from"], msg["to"], msg["kind"]),
                         (1, "dept:workshop", "owner", "waiting_new"))
        self.assertNotIn("SECRET", json.dumps(msg))

    def test_every_socket_receives_it(self):
        c1, _ = self.open_client()
        c2, _ = self.open_client()
        self.flow.observe_waiting([item()])
        self.assertEqual(c1.recv_json(type="flow")["id"], c2.recv_json(type="flow")["id"])


class FlowRouteTests(ap2.Base, unittest.TestCase):
    def test_route_and_since(self):
        rt = self.rt
        rt.flow.observe_waiting([])
        rt.flow.observe_waiting(rt.waiting_items()[0])
        got = self.get("/v1/flow")
        self.assertEqual(got[0], 200)
        body = got[1]
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["events"][0]["kind"], "waiting_new")
        self.assertNotIn("Pick one", json.dumps(body))
        at = body["events"][0]["at"]
        self.assertEqual(self.get("/v1/flow?since=%s" % (at - 1))[1]["total"], 1)
        self.assertEqual(self.get("/v1/flow?since=%s" % at)[1]["total"], 0)
        self.assertEqual(self.get("/v1/flow?since=abc")[0], 400)
        self.assertEqual(self.get("/v1/flow?since=nan")[0], 400)

    def test_flow_tick_feeds_without_replay(self):
        rt = self.rt
        rt.flow_tick(rt.now())
        self.assertEqual(rt.flow.events(), [])
        rt.flow_tick(rt.now())
        self.assertEqual(rt.flow.events(), [])


if __name__ == "__main__":
    unittest.main()
