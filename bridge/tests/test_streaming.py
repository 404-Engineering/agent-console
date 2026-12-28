import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import base64
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest

from console_bridge import streaming
from console_bridge import websocket as w
from console_bridge.devices import Device, save_devices
from console_bridge.herdr_client import HerdrClient, StateStore
from console_bridge.server import BridgeApp, make_server
from console_bridge.streaming import ObserverManager, StreamError, StreamHub
from console_bridge.whois import Identity, WhoisError

from tests import _tripwire
from tests.fake_herdr import FakeHerdr
from tests.test_server import MAC, OWNER, PEER, SELF, StubWhois, make_config
from tests.test_websocket import WSClient

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_OBS = os.path.join(HERE, "fixtures", "streaming", "fake_observe.py")
with open(os.path.join(HERE, "fixtures", "herdr", "snapshot.json")) as _f:
    BASE_SNAP = json.load(_f)


def make_snapshot(extra=3):
    snap = copy.deepcopy(BASE_SNAP)
    for i in range(extra):
        snap["panes"].append({"pane_id": "w9:p%d" % i, "terminal_id": "term_x%d" % i,
                              "workspace_id": "w9", "tab_id": "w9:t1", "agent_status": "idle",
                              "revision": 1, "cwd": "/tmp"})
    return snap


def pid_alive(pid):
    # FX0: signal 0 through the tripwire, which refuses any pid this test run did not start.
    return _tripwire.child_alive(pid)


def b3_threads():
    return [t for t in threading.enumerate() if t.name.startswith("b3-")]


def wait_for(pred, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class FakeSink:
    def __init__(self):
        self.msgs = []
        self.ended_reasons = []
        self.refuse_droppable = False
        self.lock = threading.Lock()

    def deliver(self, watch, msg, droppable):
        if droppable and self.refuse_droppable:
            return False
        with self.lock:
            self.msgs.append(msg)
        return True

    def ended(self, watch, reason):
        self.ended_reasons.append(reason)

    def of(self, type_):
        with self.lock:
            return [m for m in self.msgs if m["type"] == type_]

    def frames(self):
        return self.of("frame")


class StreamBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctl = os.path.join(self.tmp.name, "ctl")
        os.mkdir(self.ctl)
        self.snap = make_snapshot()
        self.store = StateStore("linux")
        self.store.apply_snapshot(copy.deepcopy(self.snap))
        self.fh = FakeHerdr(self.snap, screens={"w1:p1": "\x1b[1mscreen one\x1b[0m\nline two"})
        self.addCleanup(self.fh.kill)
        self.client = HerdrClient(self.fh.path, timeout=2)
        self.mgr = self.make_manager()
        self.addCleanup(self.mgr.shutdown)

    def make_manager(self, **kw):
        opts = dict(stall_s=0.6, restart_backoff=(0.05,), tick=0.05, failure_window_s=60,
                    full_restart_gap_s=0.2, poll_s=0.2,
                    env=dict(os.environ, FAKE_OBSERVE_DIR=self.ctl))
        opts.update(kw)
        return ObserverManager([sys.executable, "-I", FAKE_OBS], self.store, self.client, **opts)

    def behave(self, name, **cfg):
        with open(os.path.join(self.ctl, name + ".json"), "w") as f:
            json.dump(cfg, f)

    def starts(self):
        p = os.path.join(self.ctl, "starts.log")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [line.split() for line in f if line.strip()]

    def pids(self):
        return [int(s[3]) for s in self.starts()]

    def bump_revision(self, tid, revision):
        for p in self.snap["panes"] + self.snap.get("agents", []):
            if p.get("terminal_id") == tid:
                p["revision"] = revision
        self.store.apply_snapshot(copy.deepcopy(self.snap))


# ---------------------------------------------------------------------------
# Observer manager
# ---------------------------------------------------------------------------

class ObserverTests(StreamBase):
    def test_frames_forwarded_with_clamped_size_and_seq(self):
        sink = FakeSink()
        self.mgr.watch("term_aaa1", 9999, 1, sink)
        self.assertTrue(wait_for(lambda: len(sink.frames()) >= 6))
        self.assertEqual(self.starts()[0][:3], ["term_aaa1", str(streaming.COLS_MAX), str(streaming.ROWS_MIN)])
        opened = sink.msgs[0]
        self.assertEqual((opened["type"], opened["mode"], opened["cols"], opened["rows"], opened["v"]),
                         ("stream_opened", "observe", streaming.COLS_MAX, streaming.ROWS_MIN, 1))
        frames = sink.frames()
        self.assertTrue(frames[0]["full"])
        self.assertFalse(frames[1]["full"])
        self.assertEqual([f["seq"] for f in frames], list(range(1, len(frames) + 1)))
        raw = base64.b64decode(frames[0]["bytes"])
        self.assertIn(b"fake pane", raw)
        self.assertEqual(frames[0]["mode"], "observe")
        self.assertEqual(frames[0]["encoding"], "ansi")

    def test_argv_is_read_only_observe(self):
        obs = streaming.Observer("term_aaa1", 120, 40)
        argv = self.mgr._argv(obs)
        self.assertEqual(argv[-7:], ["terminal", "session", "observe", "term_aaa1", "--cols", "120", "--rows", "40"][-7:])
        self.assertIn("observe", argv)
        self.assertNotIn("control", argv)
        self.assertNotIn("--takeover", argv)

    def test_two_watchers_share_one_observer(self):
        a, b = FakeSink(), FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, a)
        self.assertTrue(wait_for(lambda: len(a.frames()) >= 3))
        self.mgr.watch("term_aaa1", 120, 40, b)
        self.assertTrue(wait_for(lambda: len(b.frames()) >= 6))
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mgr.observer_count(), 1)
        # the late joiner starts from a full frame (replayed) and then gets contiguous deltas
        fb = b.frames()
        self.assertTrue(fb[0]["full"])
        seqs = [f["seq"] for f in fb]
        self.assertEqual(seqs, list(range(seqs[0], seqs[0] + len(seqs))))
        # another size is another observer
        c = FakeSink()
        self.mgr.watch("term_aaa1", 80, 24, c)
        self.assertEqual(self.mgr.observer_count(), 2)

    def test_observer_stopped_when_last_watcher_leaves(self):
        a, b = FakeSink(), FakeSink()
        wa = self.mgr.watch("term_aaa1", 120, 40, a)
        wb = self.mgr.watch("term_aaa1", 120, 40, b)
        self.assertTrue(wait_for(lambda: self.starts()))
        pid = self.pids()[0]
        self.mgr.unwatch(wa)
        self.assertEqual(self.mgr.observer_count(), 1)
        self.assertTrue(pid_alive(pid))
        self.mgr.unwatch(wb)
        self.assertEqual(self.mgr.observer_count(), 0)
        self.assertTrue(wait_for(lambda: not pid_alive(pid)))
        n = len(b.frames())
        time.sleep(0.2)
        self.assertEqual(len(b.frames()), n)

    def test_unknown_and_gone_terminals_refused(self):
        with self.assertRaises(StreamError) as cm:
            self.mgr.watch("term_nope", 120, 40, FakeSink())
        self.assertEqual(cm.exception.code, "unknown_terminal")
        for bad in (None, "", "x" * 200, 5):
            with self.assertRaises(StreamError):
                self.mgr.watch(bad, 120, 40, FakeSink())
        self.snap["panes"] = [p for p in self.snap["panes"] if p["terminal_id"] != "term_x0"]
        self.store.apply_snapshot(copy.deepcopy(self.snap))
        with self.assertRaises(StreamError) as cm:
            self.mgr.watch("term_x0", 120, 40, FakeSink())
        self.assertEqual(cm.exception.code, "terminal_gone")
        self.assertEqual(self.starts(), [])

    def test_observer_limit(self):
        mgr = self.make_manager(max_observers=2)
        self.addCleanup(mgr.shutdown)
        mgr.watch("term_aaa1", 120, 40, FakeSink())
        mgr.watch("term_aaa2", 120, 40, FakeSink())
        mgr.watch("term_aaa2", 120, 40, FakeSink())     # joining is fine
        with self.assertRaises(StreamError) as cm:
            mgr.watch("term_bbb1", 120, 40, FakeSink())
        self.assertEqual(cm.exception.code, "server_busy")
        self.assertEqual(mgr.observer_count(), 2)

    def test_silent_observer_restarted(self):
        self.behave("term_aaa1", mode="silent")
        self.mgr.watch("term_aaa1", 120, 40, FakeSink())
        self.assertTrue(wait_for(lambda: len(self.starts()) >= 2, timeout=5))
        self.assertTrue(any("stalled" in line for line in self.mgr.log))
        self.assertTrue(wait_for(lambda: not pid_alive(self.pids()[0])))

    def test_stall_after_output_moved_restarts(self):
        self.behave("term_aaa1", mode="stall_after", n=1)
        sink = FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: sink.frames()))
        time.sleep(1.0)       # idle pane: silence alone is not a stall
        self.assertEqual(len(self.starts()), 1)
        self.behave("term_aaa1", mode="frames")
        self.bump_revision("term_aaa1", 99)     # the pane changed, the observer said nothing
        self.assertTrue(wait_for(lambda: len(self.starts()) == 2, timeout=5))
        self.assertTrue(wait_for(lambda: len(sink.frames()) >= 4))
        seqs = [f["seq"] for f in sink.frames()]
        self.assertEqual(seqs, sorted(seqs))     # the bridge seq keeps counting across restarts
        self.assertEqual(len(set(seqs)), len(seqs))

    def test_repeated_failure_switches_to_fallback(self):
        self.behave("term_aaa1", mode="die")
        sink = FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: sink.of("stream_mode"), timeout=5))
        self.assertEqual(len(self.starts()), 3)
        mode = sink.of("stream_mode")[0]
        self.assertEqual((mode["mode"], mode["terminal_id"]), ("fallback", "term_aaa1"))
        self.assertTrue(wait_for(lambda: sink.frames()))
        f = sink.frames()[0]
        self.assertEqual((f["mode"], f["full"]), ("fallback", True))
        raw = base64.b64decode(f["bytes"]).decode()
        self.assertIn("screen one", raw)
        self.assertIn("\r\nline two", raw)
        self.assertIn(("pane.read", {"pane_id": "w1:p1", "source": "visible", "format": "ansi"}),
                      self.fh.requests)
        # unchanged screen: no repeat frames
        time.sleep(0.6)
        self.assertEqual(len(sink.frames()), 1)
        self.fh.screens["w1:p1"] = "changed"
        self.assertTrue(wait_for(lambda: len(sink.frames()) == 2))
        time.sleep(0.5)
        self.assertEqual(len(self.starts()), 3)          # no more observer starts
        # a second watcher joining a fallback stream gets the current screen
        other = FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, other)
        self.assertEqual(other.msgs[0]["mode"], "fallback")
        self.assertTrue(wait_for(lambda: other.frames()))

    def test_die_after_frames_counts_as_failures(self):
        self.behave("term_aaa1", mode="die_after", n=2)
        sink = FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: sink.of("stream_mode"), timeout=5))
        self.assertEqual(len(self.starts()), 3)

    def test_garbage_output_restarts(self):
        self.behave("term_aaa1", mode="garbage")
        self.mgr.watch("term_aaa1", 120, 40, FakeSink())
        self.assertTrue(wait_for(lambda: len(self.starts()) >= 2))
        self.assertTrue(any("bad output" in line for line in self.mgr.log))

    def test_backpressure_drops_and_resyncs(self):
        self.behave("term_aaa1", mode="frames", interval=0.02)
        sink = FakeSink()
        w_ = self.mgr.watch("term_aaa1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: len(sink.frames()) >= 4))
        sink.refuse_droppable = True             # the socket's buffer is full
        time.sleep(0.4)
        self.assertEqual(len(sink.of("resync")), 1)   # one marker, not one per dropped frame
        self.assertTrue(w_.awaiting_full)
        n = len(sink.msgs)
        sink.refuse_droppable = False
        self.assertTrue(wait_for(lambda: len(sink.frames()) > n, timeout=5))
        after = [m for m in sink.msgs[n:] if m["type"] == "frame"]
        self.assertTrue(after[0]["full"])       # resumes with a full frame
        self.assertGreaterEqual(len(self.starts()), 1)

    def test_terminal_closed_record_ends_streams(self):
        self.behave("term_aaa1", mode="closed")
        sink = FakeSink()
        self.mgr.watch("term_aaa1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: sink.ended_reasons))
        self.assertEqual(sink.ended_reasons, ["terminal closed"])
        self.assertEqual(self.mgr.observer_count(), 0)
        time.sleep(0.3)
        self.assertEqual(len(self.starts()), 1)    # not restarted

    def test_terminal_gone_from_store_ends_streams(self):
        sink = FakeSink()
        self.mgr.watch("term_x1", 120, 40, sink)
        self.assertTrue(wait_for(lambda: sink.frames()))
        self.snap["panes"] = [p for p in self.snap["panes"] if p["terminal_id"] != "term_x1"]
        self.store.apply_snapshot(copy.deepcopy(self.snap))
        self.assertTrue(wait_for(lambda: sink.ended_reasons))
        self.assertEqual(sink.ended_reasons, ["terminal gone"])
        self.assertTrue(wait_for(lambda: not pid_alive(self.pids()[0])))

    def test_shutdown_leaves_no_processes_or_threads(self):
        self.behave("term_aaa2", mode="silent")
        for tid in ("term_aaa1", "term_aaa2", "term_bbb1"):
            self.mgr.watch(tid, 120, 40, FakeSink())
        self.assertTrue(wait_for(lambda: len(self.starts()) == 3))
        pids = self.pids()
        self.mgr.shutdown()
        self.assertEqual(self.mgr.observer_count(), 0)
        for pid in pids:
            self.assertFalse(pid_alive(pid), pid)
        self.assertTrue(wait_for(lambda: not b3_threads()), b3_threads())
        with self.assertRaises(StreamError):
            self.mgr.watch("term_aaa1", 120, 40, FakeSink())


# ---------------------------------------------------------------------------
# Through the server
# ---------------------------------------------------------------------------

class ServerStreamBase(StreamBase):
    def setUp(self):
        super().setUp()
        self.config = make_config(self.tmp.name)
        save_devices(self.config.devices_path, [Device("Mac", MAC)], SELF)
        self.whois = StubWhois()
        self.app = BridgeApp(self.config, whois=self.whois)
        self.hub = StreamHub(self.app, self.store, self.mgr, recheck_s=0.2, heartbeat_s=0.4,
                             derive_every_s=0.2,
                             ws_options={"tick": 0.02, "close_timeout": 0.3})
        streaming.install(self.app, self.hub)
        self.srv = make_server(self.app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        self.port = self.srv.server_address[1]
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.hub.shutdown)
        self.clients = []
        self.addCleanup(lambda: [c.close() for c in self.clients])

    def connect(self, **kw):
        c, status, head = WSClient.connect(self.port, **kw)
        if c is not None:
            self.clients.append(c)
        return c, status, head

    def open_client(self):
        c, status, _ = self.connect()
        self.assertEqual(status, 101)
        snap = c.recv_json(type="snapshot")
        self.assertIsNotNone(snap)
        return c, snap

    def audit_lines(self):
        d = self.config.audit_dir
        out = []
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name)) as f:
                out += [json.loads(line) for line in f]
        return out

    def touch_devices(self, devices, bump):
        save_devices(self.config.devices_path, devices, SELF)
        st = os.stat(self.config.devices_path)
        os.utime(self.config.devices_path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 10 ** 9))


class UpgradeTests(ServerStreamBase):
    def assertRefused(self, status=403, **kw):
        c, got, head = self.connect(**kw)
        self.assertIsNone(c)
        self.assertEqual(got, status)
        self.assertNotIn(b"Upgrade: websocket", head)
        self.assertEqual(self.hub.session_count(), 0)

    def test_unlisted_device_refused_without_upgrade(self):
        self.whois.identity = Identity(OWNER, "nOTHER1CNTRL", "x", ())
        self.assertRefused(403)
        self.assertEqual(self.audit_lines()[-1]["reason"], "node not listed")

    def test_whois_failure_refused(self):
        self.whois.error = WhoisError("timed out")
        self.assertRefused(403)

    def test_tagged_and_wrong_user_refused(self):
        self.whois.identity = Identity("tagged-devices", "nTP1CNTRL", "tp", ("tag:x",))
        self.assertRefused(403)
        self.whois.identity = Identity("other@example.org", MAC, "mac", ())
        self.assertRefused(403)

    def test_peer_refused(self):
        self.whois.identity = Identity("tagged-devices", PEER, "mac-server", ("tag:agent-server",))
        self.assertRefused(403)
        self.assertEqual(self.audit_lines()[-1]["reason"], "peer node: health only")

    def test_browser_origin_refused(self):
        self.assertRefused(403, headers={"Origin": "https://example.com"})
        self.assertIn("Origin", self.audit_lines()[-1]["reason"])

    def test_bad_handshakes(self):
        self.assertRefused(400, headers={"Sec-WebSocket-Key": None})
        self.assertRefused(426, headers={"Sec-WebSocket-Version": "8"})
        self.assertRefused(400, headers={"Upgrade": None})

    def test_audit_failure_refuses_upgrade(self):
        class BrokenAudit:
            def append(self, record):
                raise OSError("disk full")
        self.app.audit = BrokenAudit()
        self.assertRefused(503)

    def test_upgrade_audited(self):
        c, snap = self.open_client()
        rec = self.audit_lines()[-1]
        self.assertEqual((rec["event"], rec["status"], rec["path"], rec["device"]),
                         ("stream.upgrade", 101, "/v1/stream", "Mac"))
        c.send_frame(w.OP_CLOSE, w.close_payload(1000))
        self.assertTrue(wait_for(lambda: self.audit_lines()[-1].get("event") == "stream.closed"))

    def test_no_hub_no_upgrade(self):
        app = BridgeApp(self.config, whois=self.whois)
        srv = make_server(app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            c, status, _ = WSClient.connect(srv.server_address[1])
            self.assertIsNone(c)
            self.assertEqual(status, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_removed_device_closes_socket(self):
        c, snap = self.open_client()
        self.touch_devices([Device("iPad", "nIPAD1CNTRL")], 5)
        self.assertEqual(c.wait_close(timeout=5), (w.CLOSE_POLICY, "forbidden"))
        self.assertTrue(wait_for(lambda: any(r.get("event") == "stream.revoked"
                                             for r in self.audit_lines())))
        self.assertTrue(wait_for(lambda: self.hub.session_count() == 0))

    def test_listed_device_kept_open(self):
        c, snap = self.open_client()
        time.sleep(0.6)          # several re-checks
        c.send_json({"op": "ping", "id": 7})
        self.assertEqual(c.recv_json(type="pong")["id"], 7)


class StateStreamTests(ServerStreamBase):
    def test_snapshot_then_changes(self):
        c, snap = self.open_client()
        self.assertEqual(snap["v"], 1)
        self.assertEqual(snap["server"]["id"], "linux")
        tids = {s["terminal_id"]: s for s in snap["sessions"]}
        self.assertEqual(len(tids), len(self.snap["panes"]))
        self.assertEqual(tids["term_aaa1"]["state"], "working")
        self.assertEqual(len(snap["workspaces"]), len(self.snap["workspaces"]))
        for p in self.snap["panes"]:
            if p["terminal_id"] == "term_aaa1":
                p["agent_status"] = "done"
        for a in self.snap.get("agents", []):
            if a.get("terminal_id") == "term_aaa1":
                a["agent_status"] = "done"
        self.store.apply_snapshot(copy.deepcopy(self.snap))
        ch = c.recv_json(type="changes")
        self.assertEqual([s["terminal_id"] for s in ch["sessions"]], ["term_aaa1"])
        self.assertEqual(ch["sessions"][0]["state"], "done")
        self.assertEqual(ch["removed"], [])
        self.assertGreater(ch["counter"], snap["counter"])

    def test_heartbeat(self):
        c, snap = self.open_client()
        hb = c.recv_json(type="heartbeat", timeout=3)
        self.assertIsNotNone(hb)
        self.assertIn("counter", hb)

    def test_ping_and_resnapshot(self):
        c, _ = self.open_client()
        c.send_json({"op": "ping", "id": "abc"})
        self.assertEqual(c.recv_json(type="pong")["id"], "abc")
        c.send_json({"op": "resnapshot"})
        self.assertIsNotNone(c.recv_json(type="snapshot"))

    def test_unknown_ops_refused_and_logged(self):
        c, _ = self.open_client()
        for op in ("send_text", "send_keys", "prompt", "control"):
            c.send_json({"op": op, "terminal_id": "term_aaa1", "text": "rm -rf /"})
            err = c.recv_json(type="error")
            self.assertEqual((err["code"], err["op"]), ("unknown_op", op))
        c.send_frame(w.OP_BINARY, b"\x00")
        self.assertEqual(c.recv_json(type="error")["code"], "bad_op")
        c.send_frame(w.OP_TEXT, b"not json")
        self.assertEqual(c.recv_json(type="error")["code"], "bad_op")
        refused = [r for r in self.audit_lines() if r.get("event") == "stream.refused_op"]
        self.assertEqual(refused[0]["op"], "send_text")
        self.assertEqual(len(refused), streaming.MAX_AUDITED_BAD_OPS)
        # no herdr call other than the fallback-free read set was made
        self.assertEqual([m for m in self.fh.methods() if m not in ("pane.read",)], [])

    def test_too_many_bad_ops_close(self):
        c, _ = self.open_client()
        for _ in range(streaming.MAX_BAD_OPS):
            c.send_json({"op": "nope"})
        self.assertEqual(c.wait_close(), (w.CLOSE_POLICY, "too many refused ops"))


class TerminalStreamTests(ServerStreamBase):
    def test_open_frames_close(self):
        c, _ = self.open_client()
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
        opened = c.recv_json(type="stream_opened")
        self.assertEqual((opened["terminal_id"], opened["mode"]), ("term_aaa1", "observe"))
        f = c.recv_json(type="frame")
        self.assertTrue(f["full"])
        self.assertIn(b"fake pane", base64.b64decode(f["bytes"]))
        self.assertFalse(c.recv_json(type="frame")["full"])
        pid = self.pids()[0]
        rec = [r for r in self.audit_lines() if r.get("event") == "stream.open"][-1]
        self.assertEqual((rec["terminal_id"], rec["cols"], rec["rows"]), ("term_aaa1", 120, 40))
        c.send_json({"op": "close", "terminal_id": "term_aaa1"})
        closed = c.recv_json(type="stream_closed")
        self.assertEqual(closed["reason"], "closed by client")
        self.assertTrue(wait_for(lambda: not pid_alive(pid)))
        self.assertEqual(self.mgr.observer_count(), 0)

    def test_open_validation(self):
        c, _ = self.open_client()
        c.send_json({"op": "open", "terminal_id": "term_nope", "cols": 120, "rows": 40})
        self.assertEqual(c.recv_json(type="error")["code"], "unknown_terminal")
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": "120", "rows": 40})
        self.assertEqual(c.recv_json(type="error")["code"], "bad_request")
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": True, "rows": 40})
        self.assertEqual(c.recv_json(type="error")["code"], "bad_request")
        c.send_json({"op": "close", "terminal_id": "term_aaa1"})
        self.assertEqual(c.recv_json(type="error")["code"], "not_open")
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 100000, "rows": -3})
        opened = c.recv_json(type="stream_opened")
        self.assertEqual((opened["cols"], opened["rows"]), (streaming.COLS_MAX, streaming.ROWS_MIN))

    def test_two_sockets_share_one_observer(self):
        a, _ = self.open_client()
        b, _ = self.open_client()
        for c in (a, b):
            c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
            self.assertTrue(c.recv_json(type="frame")["full"])
        self.assertEqual(len(self.starts()), 1)
        pid = self.pids()[0]
        a.send_json({"op": "close", "terminal_id": "term_aaa1"})
        a.recv_json(type="stream_closed")
        self.assertTrue(pid_alive(pid))
        self.assertIsNotNone(b.recv_json(type="frame"))
        b.close()             # abrupt: the socket's cleanup must stop the observer
        self.assertTrue(wait_for(lambda: not pid_alive(pid), timeout=5))
        self.assertTrue(wait_for(lambda: self.mgr.observer_count() == 0))

    def test_per_socket_limit(self):
        c, _ = self.open_client()
        tids = ["term_aaa1", "term_aaa2", "term_bbb1", "term_x0", "term_x1"]
        for tid in tids[:4]:
            c.send_json({"op": "open", "terminal_id": tid, "cols": 80, "rows": 24})
            self.assertEqual(c.recv_json(type="stream_opened")["terminal_id"], tid)
        c.send_json({"op": "open", "terminal_id": tids[4], "cols": 80, "rows": 24})
        self.assertEqual(c.recv_json(type="error")["code"], "too_many_streams")
        # re-opening one already open (new size) is not a fifth
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 100, "rows": 30})
        opened = c.recv_json(type="stream_opened")
        self.assertEqual((opened["terminal_id"], opened["cols"]), ("term_aaa1", 100))
        self.assertTrue(wait_for(lambda: self.mgr.observer_count() == 4))

    def test_global_observer_limit(self):
        self.hub.observers = mgr = self.make_manager(max_observers=1)
        self.addCleanup(mgr.shutdown)
        a, _ = self.open_client()
        a.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 80, "rows": 24})
        a.recv_json(type="stream_opened")
        a.send_json({"op": "open", "terminal_id": "term_aaa2", "cols": 80, "rows": 24})
        self.assertEqual(a.recv_json(type="error")["code"], "server_busy")

    def test_fallback_mode_told_to_client(self):
        self.behave("term_aaa1", mode="die")
        c, _ = self.open_client()
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
        mode = c.recv_json(type="stream_mode")
        self.assertEqual(mode["mode"], "fallback")
        f = c.recv_json(type="frame")
        self.assertEqual((f["mode"], f["full"]), ("fallback", True))

    def test_slow_socket_gets_resync(self):
        # A tiny soft limit: frames are dropped for this socket while its queue is non-empty.
        self.hub.ws_options.update(soft_limit=0)
        self.behave("term_aaa1", mode="frames", interval=0.005)
        c, _ = self.open_client()
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
        self.assertIsNotNone(c.recv_json(type="resync", timeout=5))

    def test_shutdown_closes_sockets_and_stops_everything(self):
        a, _ = self.open_client()
        b, _ = self.open_client()
        a.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
        b.send_json({"op": "open", "terminal_id": "term_bbb1", "cols": 120, "rows": 40})
        a.recv_json(type="frame")
        b.recv_json(type="frame")
        pids = self.pids()
        self.assertEqual(len(pids), 2)
        t = threading.Thread(target=self.hub.shutdown)
        t.start()
        self.assertEqual(a.wait_close()[0], w.CLOSE_GOING_AWAY)
        self.assertEqual(b.wait_close()[0], w.CLOSE_GOING_AWAY)
        a.send_frame(w.OP_CLOSE, w.close_payload(1001))
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.hub.session_count(), 0)
        self.assertEqual(self.mgr.observer_count(), 0)
        for pid in pids:
            self.assertFalse(pid_alive(pid))
        self.assertTrue(wait_for(lambda: not b3_threads()), b3_threads())
        # no new streams after shutdown
        c, status, _ = WSClient.connect(self.port)
        self.assertIsNone(c)
        self.assertEqual(status, 503)


if __name__ == "__main__":
    unittest.main()
