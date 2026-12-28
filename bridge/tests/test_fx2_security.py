"""FX2: regression tests for SR1's findings F2, F7, F10, F12 and F13.

SR1's proof tests (notes/agent-console-sr1-files/proof_test.py) passed while each weakness was
present; the tests here are their inverses (named `*_regression`) plus tests for the fixes.
Fake herdr, fake whois, temp folders and 127.0.0.1 port 0 only. No recipe is run for real: the
real runner only runs short harmless Python children in a temp folder.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import copy
import io
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

from console_bridge import control, lifecycle, streaming
from console_bridge import waiting_answer as wa
from console_bridge.audit import AuditLog
from console_bridge.control import KEYS, TEXT, T2, Controller, decide_tier
from console_bridge.herdr_client import HerdrClient
from console_bridge.herdr_input import KEY_ALLOW_LIST
from console_bridge.lifecycle import Lifecycle
from console_bridge.streaming import ObserverManager, StreamError

from tests.test_control import (DEPTS, MAC_CALLER, NOW, PERM, PERM_OTHER, Clock,
                                ControllerCase, FakeNotifier, RecordingAudit, make_snapshot,
                                set_status, view)
from tests.test_control_routes import RoutesCase
from tests.test_herdr_input import InputFakeHerdr
from tests.test_streaming import FakeSink, ServerStreamBase, StreamBase, wait_for
from tests.test_waiting_answer import ITEM_ID, AnswerCase, item_text

UNSAFE_KEYS = sorted(KEY_ALLOW_LIST - control.BLOCKED_SAFE_KEYS)


# ================================================================== F2: keys to a blocked agent
class F2TierTest(unittest.TestCase):
    def test_every_answering_key_refused_while_blocked(self):
        self.assertTrue(UNSAFE_KEYS)
        for k in UNSAFE_KEYS:
            d = decide_tier(KEYS, view(herdr_status="blocked"), DEPTS, keys=[k])
            self.assertFalse(d.allowed, k)
            self.assertEqual(d.code, "use_approve")

    def test_esc_and_ctrl_c_stay_tier_2(self):
        for keys in (["esc"], ["ctrl+c"], ["esc", "ctrl+c", "esc"]):
            d = decide_tier(KEYS, view(herdr_status="blocked"), DEPTS, keys=keys)
            self.assertTrue(d.allowed, keys)
            self.assertEqual(d.tier, T2)

    def test_a_safe_key_does_not_carry_an_unsafe_one(self):
        d = decide_tier(KEYS, view(herdr_status="blocked"), DEPTS, keys=["esc", "1"])
        self.assertEqual((d.allowed, d.code), (False, "use_approve"))

    def test_not_blocked_agents_and_shells_unchanged(self):
        for st in ("idle", "working", "done"):
            self.assertEqual(decide_tier(KEYS, view(herdr_status=st), DEPTS, keys=["1"]).tier, T2)
        shell = view(agent=None, herdr_status="unknown")
        self.assertTrue(decide_tier(KEYS, shell, DEPTS, keys=["enter"]).allowed)


class F2ControllerTest(ControllerCase):
    def test_f2_keys_pending_lands_on_a_different_prompt_regression(self):
        # SR1: keys ["1"] to the blocked agent opened a Tier 2 pending; the prompt changed; the
        # confirm sent "1", approving the new prompt. Now the request itself is refused.
        status, body = self.keys("term_bbb1", ["1"])
        self.assertEqual((status, body.get("code")), (409, "use_approve"), body)
        self.assertIn("/v1/approve", body["message"])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)
        self.fake.screens["w2:p1"] = PERM_OTHER
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.last()["code"], "use_approve")

    def test_f2b_keys_route_skips_the_approval_rate_limit_regression(self):
        for _ in range(5):
            self.assertRefused(self.keys("term_bbb1", ["1"]), 409, "use_approve")
        self.assertEqual(self.fake.inputs(), [])
        codes = [self.approve("term_bbb1")[0] for _ in range(4)]
        self.assertEqual(codes, [202, 202, 202, 429])

    def test_every_answering_key_refused_on_the_route(self):
        for k in UNSAFE_KEYS:
            self.assertRefused(self.keys("term_bbb1", [k]), 409, "use_approve")
        self.assertEqual(self.fake.inputs(), [])

    def test_esc_to_blocked_agent_still_works(self):
        for keys in (["esc"], ["ctrl+c"]):
            status, body = self.keys("term_bbb1", keys)
            self.assertEqual(status, 202, body)
            self.assertEqual(self.confirm(body["pending"])[0], 200)
        self.assertEqual(self.fake.inputs(), [
            ("pane.send_keys", {"pane_id": "w2:p1", "keys": ["esc"]}),
            ("pane.send_keys", {"pane_id": "w2:p1", "keys": ["ctrl+c"]})])

    def test_pending_on_idle_agent_refused_once_it_shows_a_prompt(self):
        # "1" asked while the agent is idle, and by the confirm a prompt is up: nothing sent.
        status, body = self.keys("term_aaa2", ["1"])
        self.assertEqual(status, 202, body)
        self.fake.snapshot = set_status(self.snap, "term_aaa2", "blocked")
        self.fake.screens["w1:p2"] = PERM
        status, body = self.confirm(body["pending"])
        self.assertEqual(status, 409, body)
        self.assertIn(body["code"], ("state_changed", "use_approve"))
        self.assertEqual(self.fake.inputs(), [])

    def test_approve_still_binds_the_prompt_hash(self):
        p = self.approve("term_bbb1")[1]["pending"]
        self.fake.screens["w2:p1"] = PERM_OTHER
        status, body = self.confirm(p)
        self.assertEqual(status, 409, body)
        self.assertEqual(self.fake.inputs(), [])


class F2RouteTest(RoutesCase):
    def test_f2_keys_route_refuses_answering_keys_regression(self):
        # SR1's HTTP proof: POST /v1/input/keys ["1"] to the blocked agent gave 202, then the
        # confirm sent "1". Now: 409 use_approve, no pending, nothing sent.
        status, body = self.request("POST", "/v1/input/keys", {"terminal_id": "term_bbb1",
                                                               "keys": ["1"]})
        self.assertEqual((status, body.get("code")), (409, "use_approve"), body)
        self.assertEqual(self.request("GET", "/v1/pending")[1]["total"], 0)
        status, body = self.request("POST", "/v1/input/keys", {"terminal_id": "term_bbb1",
                                                               "keys": ["esc"]})
        self.assertEqual(status, 202, body)
        self.assertEqual(self.fake.inputs(), [])


# ================================================================== F10: monotonic intervals
class TwoClocks:
    def __init__(self):
        self.wall, self.mono = Clock(NOW), Clock(1000.0)


class F10ControllerTest(ControllerCase):
    def setUp(self):
        super().setUp()
        self.c = TwoClocks()
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: list(self.depts), self.notifier, herdr_socket=self.fake.path,
                              clock=self.c.wall, monotonic=self.c.mono, push_async=False,
                              input_timeout=2)

    def test_default_is_the_monotonic_clock(self):
        ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2), lambda: [],
                         herdr_socket=self.fake.path)
        self.assertIs(ctl.mono, time.monotonic)
        self.assertIs(ctl.clock, time.time)
        fake = Clock()
        ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2), lambda: [],
                         herdr_socket=self.fake.path, clock=fake)
        self.assertIs(ctl.mono, fake)            # one fake drives both in older tests

    def test_wall_clock_jump_forward_does_not_expire_a_pending(self):
        p = self.keys("term_aaa1", ["esc"])[1]["pending"]
        self.assertEqual(p["expires_at"], NOW + 60)          # display stays wall clock
        self.c.wall.t += 3600                                 # NTP steps the wall clock
        self.c.mono.t += 2
        self.assertEqual(self.confirm(p)[0], 200)

    def test_monotonic_expiry_even_if_wall_clock_steps_back(self):
        p = self.keys("term_aaa1", ["esc"])[1]["pending"]
        self.c.wall.t -= 3600
        self.c.mono.t += 61
        self.assertRefused(self.confirm(p), 404, "no_such_pending")      # swept first
        self.assertIn("expired", self.results())
        self.assertEqual(self.fake.inputs(), [])

    def test_confirm_own_expiry_check_is_monotonic(self):
        p = self.keys("term_aaa1", ["esc"])[1]["pending"]
        self.ctl.sweep = lambda mono_now=None: None              # reach the confirm's own check
        self.c.mono.t += 60.001                                   # wall clock unchanged
        self.assertRefused(self.confirm(p), 410, "expired")
        self.assertEqual(self.fake.inputs(), [])

    def test_sweep_uses_the_monotonic_clock(self):
        self.keys("term_aaa1", ["esc"])
        self.c.wall.t += 3600
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 1)
        self.c.mono.t += 61
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)

    def test_sensitive_wait_cannot_be_skipped_by_a_wall_clock_jump(self):
        p = self.text("term_ttt1", "buy nothing")[1]["pending"]
        self.c.wall.t += 30
        self.c.mono.t += 1
        self.assertRefused(self.confirm(p, typed="Sensitive"), 409, "too_early")
        p = self.text("term_ttt1", "buy nothing")[1]["pending"]
        self.c.mono.t += control.SENSITIVE_MIN_WAIT_S
        self.assertEqual(self.confirm(p, typed="Sensitive")[0], 200)

    def test_rate_limit_window_is_monotonic(self):
        for i in range(control.INPUTS_PER_MIN):
            self.assertEqual(self.text("term_aaa2", "n%d" % i)[0], 200)
        self.c.wall.t += 3600                                  # wall jump does not reset it
        self.assertRefused(self.text("term_aaa2", "more"), 429, "rate_limited")
        self.c.wall.t -= 7200
        self.c.mono.t += 60
        self.assertEqual(self.text("term_aaa2", "later")[0], 200)


class F10LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx2-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake = InputFakeHerdr(make_snapshot())
        self.addCleanup(self.fake.kill)
        self.audit = RecordingAudit(AuditLog(os.path.join(self.tmp, "audit")), self.fake)
        self.c = TwoClocks()
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: list(DEPTS), FakeNotifier(), herdr_socket=self.fake.path,
                              clock=self.c.wall, monotonic=self.c.mono, push_async=False)
        self.lc = Lifecycle(self.ctl, "linux", lambda: list(DEPTS), os.path.join(self.tmp, "agents"),
                            os.path.join(self.tmp, "pause"), None, runner=lambda *a: None,
                            clock=self.c.wall, home="/home/user", push_async=False)

    def test_rate_limit_and_expiry_use_the_controllers_monotonic_clock(self):
        for _ in range(lifecycle.LIFECYCLE_PER_MIN):
            status, body = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")
            self.assertEqual(status, 202, body)
        p = body["pending"]
        self.c.wall.t += 3600
        self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 429)
        self.c.mono.t += 61
        self.assertEqual(self.ctl.confirm(MAC_CALLER, {"id": p["id"], "hash": p["hash"]})[0], 404)
        self.assertTrue(any(r.get("result") == "expired" for r, _ in self.audit.lines))
        self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 202)
        self.assertEqual(self.fake.inputs(), [])


class F10WaitingTest(AnswerCase):
    def test_default_is_the_monotonic_clock(self):
        a = wa.WaitingAnswerer(self.folder, self.audit, "linux")
        self.assertIs(a.mono, time.monotonic)

    def test_rate_limit_is_monotonic_and_answered_at_is_wall(self):
        c = TwoClocks()
        self.ans = wa.WaitingAnswerer(self.folder, self.audit, "linux", controller=None,
                                      clock=c.wall, monotonic=c.mono, tz=timezone.utc)
        for i in range(wa.ANSWERS_PER_MIN):
            self.ans._limit.allow(MAC_CALLER.device_name, c.mono())
        c.wall.t += 3600
        self.assertRefused(self.answer("A"), 429, "rate_limited")
        c.mono.t += 60
        st, body = self.answer("A")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["item"]["answered_at"],
                         datetime.fromtimestamp(c.wall.t, timezone.utc).isoformat(timespec="seconds"))


# ================================================================== F7: tell only the item's department
def move_to_research(snap, terminal_id):
    snap = copy.deepcopy(snap)
    for rec in snap["panes"] + snap["agents"]:
        if rec.get("terminal_id") == terminal_id:
            rec["workspace_id"] = "w2"
            if "cwd" in rec:
                rec["cwd"] = "/home/user/agents/research"
    return snap


class F7TellTest(AnswerCase):
    def tell_lines(self):
        return [l for l, _ in self.audit.lines if l.get("action") == wa.TELL_ACTION]

    def test_other_department_not_told_answer_saved(self):
        idle = set_status(self.snap, "term_bbb1", "idle")      # research, ready for text
        self.fake.snapshot = idle
        self.write(item_text(session="linux/term_bbb1"))         # from: workshop
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(st, 200, body)
        self.assertEqual((body["tell"]["sent"], body["tell"]["code"]), (False, "other_department"))
        self.assertIn("not sent", body["tell"]["message"])
        self.assertIn(b"status: answered", self.read())
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)
        self.assertEqual([l["code"] for l in self.tell_lines()], ["other_department"])

    def test_same_department_is_told(self):
        self.fake.snapshot = set_status(self.snap, "term_bbb1", "idle")
        self.write(item_text(session="linux/term_bbb1", **{"from": "research"}))
        st, body = self.answer("A", tell_session=True)
        self.assertTrue(body["tell"]["sent"], body)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {
            "target": "w2:p1", "text": "Owner answered %s: A" % ITEM_ID})])

    def test_unmapped_pane_not_told(self):
        self.write(item_text(session="linux/term_ccc1"))          # keep-awake: no department
        st, body = self.answer("A", tell_session=True)
        self.assertEqual((st, body["tell"]["sent"]), (200, False), body)
        self.assertNotEqual(body["tell"]["code"], None)
        self.assertEqual(self.fake.inputs(), [])

    def test_pane_moves_department_between_checks(self):
        # our read: workshop; C1's fresh read: research. C1 refuses; nothing sent, no pending.
        moved = move_to_research(self.snap, "term_aaa2")
        self.fake.next_snapshots = [copy.deepcopy(self.snap), moved, moved]
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(st, 200, body)
        self.assertEqual((body["tell"]["sent"], body["tell"]["code"]), (False, "other_department"))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)
        refused = [l for l, _ in self.audit.lines if l.get("event") == "control"
                   and l.get("result") == "refused"]
        self.assertEqual([l["code"] for l in refused], ["other_department"])


class F7ControllerTest(ControllerCase):
    def test_request_bound_to_a_department(self):
        body = {"terminal_id": "term_aaa2", "text": "hello"}
        self.assertRefused(self.ctl.request(MAC_CALLER, TEXT, body, tier1_only=True,
                                            department="research"), 409, "other_department")
        self.assertEqual(self.fake.inputs(), [])
        status, resp = self.ctl.request(MAC_CALLER, TEXT, body, tier1_only=True,
                                        department="workshop")
        self.assertEqual((status, resp.get("sent")), (200, True), resp)

    def test_tier1_compare_also_checks_the_department(self):
        moved = move_to_research(self.snap, "term_aaa2")
        # the pane's fingerprint holds the workspace, so a move is caught either way; the point
        # is that nothing is sent when the second read lands elsewhere.
        self.fake.next_snapshots = [copy.deepcopy(self.snap), moved]
        status, body = self.text("term_aaa2", "hello")
        self.assertEqual((status, body.get("code")), (409, "state_changed"), body)
        self.assertEqual(self.fake.inputs(), [])


# ================================================================== F12: per-device caps
class F12ObserverTest(StreamBase):
    def test_observers_per_device(self):
        mgr = self.make_manager(max_observers_per_device=2)
        self.addCleanup(mgr.shutdown)
        a1 = mgr.watch("term_aaa1", 80, 24, FakeSink(), device="Mac")
        mgr.watch("term_aaa2", 80, 24, FakeSink(), device="Mac")
        mgr.watch("term_aaa2", 80, 24, FakeSink(), device="Mac")       # joining its own: free
        with self.assertRaises(StreamError) as cm:
            mgr.watch("term_bbb1", 80, 24, FakeSink(), device="Mac")
        self.assertEqual(cm.exception.code, "device_busy")
        mgr.watch("term_bbb1", 80, 24, FakeSink(), device="iPhone")    # another device is fine
        with self.assertRaises(StreamError):                           # joining another's: counts
            mgr.watch("term_bbb1", 80, 24, FakeSink(), device="Mac")
        self.assertEqual(mgr.device_observer_count("Mac"), 2)
        mgr.unwatch(a1)
        mgr.watch("term_bbb1", 80, 24, FakeSink(), device="Mac")
        self.assertEqual(mgr.observer_count(), 2)

    def test_one_device_cannot_take_every_observer(self):
        mgr = self.make_manager()
        self.addCleanup(mgr.shutdown)
        tids = ["term_aaa1", "term_aaa2", "term_bbb1", "term_x0", "term_x1", "term_x2"]
        sizes = [(80, 24), (100, 30)]
        opened = 0
        with self.assertRaises(StreamError) as cm:
            for tid in tids:
                for cols, rows in sizes:
                    mgr.watch(tid, cols, rows, FakeSink(), device="Mac")
                    opened += 1
        self.assertEqual(cm.exception.code, "device_busy")
        self.assertEqual(opened, streaming.MAX_OBSERVERS_PER_DEVICE)
        self.assertLess(streaming.MAX_OBSERVERS_PER_DEVICE, streaming.MAX_OBSERVERS)
        mgr.watch("term_aaa1", 120, 40, FakeSink(), device="iPhone")


class F12HubTest(ServerStreamBase):
    def test_sockets_per_device(self):
        clients = [self.open_client()[0] for _ in range(streaming.MAX_SOCKETS_PER_DEVICE)]
        self.assertEqual(self.hub.device_session_count("Mac"), streaming.MAX_SOCKETS_PER_DEVICE)
        extra, status, _ = self.connect()
        self.assertEqual(status, 101)
        err = extra.recv_json(type="error")
        self.assertEqual(err["code"], "too_many_sockets")
        self.assertEqual(extra.wait_close(timeout=5), (streaming.CLOSE_TRY_AGAIN,
                                                       "too many sockets for this device"))
        self.assertTrue(wait_for(lambda: any(r.get("event") == "stream.refused"
                                             for r in self.audit_lines())))
        self.assertTrue(wait_for(lambda: self.hub.session_count() == streaming.MAX_SOCKETS_PER_DEVICE))
        clients[0].close()
        self.assertTrue(wait_for(lambda: self.hub.session_count() < streaming.MAX_SOCKETS_PER_DEVICE))
        c, snap = self.open_client()
        c.send_json({"op": "ping", "id": 1})
        self.assertEqual(c.recv_json(type="pong")["id"], 1)

    def test_observers_per_device_over_the_socket(self):
        self.hub.observers = mgr = self.make_manager(max_observers_per_device=1)
        self.addCleanup(mgr.shutdown)
        a, _ = self.open_client()
        a.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 80, "rows": 24})
        a.recv_json(type="stream_opened")
        b, _ = self.open_client()                                        # same device, other socket
        b.send_json({"op": "open", "terminal_id": "term_aaa2", "cols": 80, "rows": 24})
        self.assertEqual(b.recv_json(type="error")["code"], "device_busy")
        b.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 80, "rows": 24})
        self.assertEqual(b.recv_json(type="stream_opened")["terminal_id"], "term_aaa1")
        self.assertEqual(mgr.observer_count(), 1)


# ================================================================== F13: recipe output in chunks
class F13RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx2r-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp, "LANG": "C.UTF-8"}

    def run_py(self, code, timeout):
        return lifecycle.subprocess_runner([sys.executable, "-I", "-c", code], self.tmp,
                                           self.env, timeout)

    def test_drain_keeps_only_the_cap_and_reads_in_chunks(self):
        class Counting(io.BytesIO):
            sizes = []

            def read(self, n=-1):
                self.sizes.append(n)
                return super().read(n)
        s = Counting(b"y" * (5 * 1024 * 1024))
        keep = []
        lifecycle._drain(s, keep, lifecycle.OUTPUT_MAX)
        self.assertEqual(sum(len(k) for k in keep), lifecycle.OUTPUT_MAX)
        self.assertTrue(all(0 < n <= lifecycle.READ_CHUNK for n in Counting.sizes))
        self.assertEqual(s.tell(), 5 * 1024 * 1024)           # the rest was read and dropped

    def test_large_output_is_cut_at_64_kib(self):
        res = self.run_py("import sys\nfor _ in range(80): sys.stdout.write('z' * 65536)\n", 30)
        self.assertEqual((res.exit_code, res.timed_out), (0, False))
        self.assertEqual(res.output, "z" * lifecycle.OUTPUT_MAX)

    def test_endless_output_times_out_and_is_killed(self):
        t0 = time.monotonic()
        res = self.run_py("import sys\nwhile True: sys.stdout.write('q' * 65536)\n", 1)
        self.assertTrue(res.timed_out)
        self.assertNotEqual(res.exit_code, 0)                    # killed (-9)
        self.assertLessEqual(len(res.output), lifecycle.OUTPUT_MAX)
        self.assertLess(time.monotonic() - t0, 15)

    def test_timeout_kills_the_whole_group(self):
        # The child starts a grandchild that writes forever (same group, same pipe), then sleeps.
        # Only a group kill ends the grandchild and lets the reader see EOF.
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-I', '-c', "
                "'import sys\\nwhile True: sys.stdout.write(\"g\" * 4096); sys.stdout.flush()'])\n"
                "time.sleep(60)\n")
        t0 = time.monotonic()
        res = self.run_py(code, 1)
        self.assertTrue(res.timed_out)
        self.assertLessEqual(len(res.output), lifecycle.OUTPUT_MAX)
        self.assertLess(time.monotonic() - t0, 15)


if __name__ == "__main__":
    unittest.main()
