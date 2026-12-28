"""CR1: Retry-After on the control, lifecycle and waiting-answer 429s.

Every `rate_limited` 429 from those routes carries `retry_after` in the body (whole seconds, at
least 1: the time until the rate window lets the next request in) and, through server.py's
existing FX4 path, a `Retry-After` header with the same value. Limits, audit lines and the
refusal order are unchanged; `retry_after` is never written to the audit.

Fake herdr, fake whois, temp folders and 127.0.0.1 port 0 only. No recipe runs for real.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import json
import os
import shutil
import tempfile
import unittest
from datetime import timezone

from console_bridge import control, lifecycle
from console_bridge import waiting_answer as wa
from console_bridge.audit import AuditLog
from console_bridge.control import Controller, RateLimiter
from console_bridge.herdr_client import HerdrClient
from console_bridge.lifecycle import Lifecycle
from console_bridge.server import retry_after_seconds

from tests import test_ap2_integration as ap2
from tests.test_control import (DEPTS, MAC_CALLER, PERM_HASH, ControllerCase, FakeNotifier,
                                RecordingAudit, make_snapshot)
from tests.test_fx2_security import TwoClocks
from tests.test_herdr_input import InputFakeHerdr
from tests.test_waiting_answer import AnswerCase


# ================================================================== the limiter itself
class RateLimiterRetryAfterTest(unittest.TestCase):
    def test_time_until_the_oldest_hit_leaves_the_window(self):
        rl = RateLimiter(3, 60)
        for t in (100.0, 110.0, 120.0):
            self.assertTrue(rl.allow("dev", t))
        self.assertFalse(rl.allow("dev", 125.0))
        self.assertEqual(rl.retry_after("dev", 125.0), 35)       # 100 + 60 - 125
        self.assertFalse(rl.allow("dev", 159.9))
        self.assertTrue(rl.allow("dev", 160.0))                   # exactly then it lets one in

    def test_rounded_up_to_whole_seconds(self):
        rl = RateLimiter(1, 60)
        rl.allow("dev", 0.0)
        self.assertEqual(rl.retry_after("dev", 12.5), 48)          # 47.5 -> 48
        self.assertEqual(rl.retry_after("dev", 0.0), 60)
        self.assertIsInstance(rl.retry_after("dev", 12.5), int)

    def test_at_least_one(self):
        rl = RateLimiter(1, 60)
        rl.allow("dev", 0.0)
        for now in (59.0, 59.5, 59.9999, 60.0, 61.0, 1e6):
            with self.subTest(now=now):
                self.assertGreaterEqual(rl.retry_after("dev", now), 1)
        self.assertEqual(rl.retry_after("dev", 59.9999), 1)
        self.assertEqual(rl.retry_after("nobody", 0.0), 1)        # unknown key: 1, not 0

    def test_read_only(self):
        rl = RateLimiter(2, 60)
        rl.allow("dev", 0.0)
        rl.allow("dev", 1.0)
        before = list(rl._hits["dev"])
        rl.retry_after("dev", 30.0)
        rl.retry_after("dev", 500.0)
        self.assertEqual(list(rl._hits["dev"]), before)
        self.assertEqual(rl.retry_after("other", 0.0), 1)
        self.assertNotIn("other", rl._hits)

    def test_header_value_equals_body_value(self):
        for v in (1, 2, 35, 48, 60):
            self.assertEqual(retry_after_seconds({"retry_after": v}), v)


def assert_audit_unchanged(case, lines):
    refused = [r for r in lines if r.get("code") == "rate_limited"]
    case.assertTrue(refused)
    for r in refused:
        case.assertEqual(r.get("result"), "refused")
        case.assertNotIn("retry_after", r)


# ================================================================== control (injected monotonic clock)
class ControlRetryAfterTest(ControllerCase):
    def setUp(self):
        super().setUp()
        self.c = TwoClocks()
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: list(self.depts), self.notifier, herdr_socket=self.fake.path,
                              clock=self.c.wall, monotonic=self.c.mono, push_async=False,
                              input_timeout=2)

    def test_inputs_429_carries_retry_after(self):
        start = self.c.mono.t
        for i in range(control.INPUTS_PER_MIN):
            self.assertEqual(self.text("term_aaa2", "n%d" % i)[0], 200)
        self.c.mono.t = start + 12.5
        self.c.wall.t += 3600                                    # the wall clock plays no part
        status, body = self.text("term_aaa2", "more")
        self.assertEqual((status, body["code"]), (429, "rate_limited"), body)
        self.assertEqual(body["retry_after"], 48)                # ceil(60 - 12.5)
        self.assertEqual(body["message"], "at most %d inputs a minute" % control.INPUTS_PER_MIN)
        self.c.mono.t = start + 59.9999
        self.assertEqual(self.text("term_aaa2", "more")[1]["retry_after"], 1)
        self.c.mono.t = start + 60
        self.assertEqual(self.text("term_aaa2", "later")[0], 200)
        assert_audit_unchanged(self, [r for r, _ in self.audit.lines])

    def test_approvals_429_carries_retry_after(self):
        start = self.c.mono.t
        for dt in (0, 10, 20):
            self.c.mono.t = start + dt
            self.assertEqual(self.approve("term_bbb1")[0], 202)
        self.c.mono.t = start + 25
        status, body = self.approve("term_bbb1")
        self.assertEqual((status, body["code"]), (429, "rate_limited"), body)
        self.assertEqual(body["retry_after"], 35)                # first approval leaves at +60
        self.assertEqual(body["message"], "at most %d approvals a minute" % control.APPROVALS_PER_MIN)
        self.assertEqual(self.fake.inputs(), [])
        assert_audit_unchanged(self, [r for r, _ in self.audit.lines])

    def test_refusal_order_unchanged(self):
        # a bad body is still refused 400 before the rate limit is consulted
        for i in range(control.INPUTS_PER_MIN):
            self.text("term_aaa2", "n%d" % i)
        status, body = self.ctl.request(MAC_CALLER, control.TEXT, {"text": "no terminal"})
        self.assertEqual((status, body["code"]), (400, "bad_request"))
        self.assertNotIn("retry_after", body)


# ================================================================== lifecycle (injected monotonic clock)
class LifecycleRetryAfterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cr1-")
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

    def test_session_stop_and_department_429_carry_retry_after(self):
        start = self.c.mono.t
        for i in range(lifecycle.LIFECYCLE_PER_MIN):
            self.c.mono.t = start + i
            self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 202)
        self.c.mono.t = start + 20.25
        status, body = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")
        self.assertEqual((status, body["code"]), (429, "rate_limited"), body)
        self.assertEqual(body["retry_after"], 40)                # ceil(60 - 20.25)
        status, body = self.lc.request_department(MAC_CALLER, "ops", lifecycle.START)
        self.assertEqual((status, body["code"]), (429, "rate_limited"), body)
        self.assertEqual(body["retry_after"], 40)
        self.assertEqual(body["message"],
                         "at most %d starts/stops a minute" % lifecycle.LIFECYCLE_PER_MIN)
        self.c.mono.t = start + 59.99
        self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["retry_after"], 1)
        self.c.mono.t = start + 60.5                              # the first hit has left
        self.assertNotEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 429)
        self.assertEqual(self.fake.inputs(), [])
        assert_audit_unchanged(self, [r for r, _ in self.audit.lines])


# ================================================================== waiting answers (injected monotonic clock)
class WaitingRetryAfterTest(AnswerCase):
    def test_answer_429_carries_retry_after(self):
        c = TwoClocks()
        self.ans = wa.WaitingAnswerer(self.folder, self.audit, "linux", controller=None,
                                      clock=c.wall, monotonic=c.mono, tz=timezone.utc)
        start = c.mono.t
        for i in range(wa.ANSWERS_PER_MIN):
            self.ans._limit.allow(MAC_CALLER.device_name, start + i * 0.5)
        c.mono.t = start + 30.2
        status, body = self.answer("A")
        self.assertEqual((status, body["code"]), (429, "rate_limited"), body)
        self.assertEqual(body["retry_after"], 30)                # ceil(60 - 30.2)
        self.assertEqual(body["message"], "at most %d answers a minute" % wa.ANSWERS_PER_MIN)
        c.mono.t = start + 59.9999
        self.assertEqual(self.answer("A")[1]["retry_after"], 1)
        c.mono.t = start + 60
        self.assertEqual(self.answer("A")[0], 200)
        assert_audit_unchanged(self, [r for r, _ in self.audit.lines])


# ================================================================== over HTTP: header and body agree
class HttpRetryAfterTest(ap2.Base, unittest.TestCase):
    READ_ONLY = False

    def raw(self, method, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=json.dumps(body),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), (json.loads(data) if data else None)
        finally:
            conn.close()

    def assert_429(self, method, path, body, expected):
        status, headers, out = self.raw(method, path, body)
        self.assertEqual((status, out.get("error"), out.get("code")),
                         (429, "refused", "rate_limited"), out)
        self.assertEqual(out["retry_after"], expected)
        self.assertEqual(headers.get("Retry-After"), str(expected))
        return out

    def test_input_text(self):
        start = self.clock.t
        for i in range(control.INPUTS_PER_MIN):
            self.assertEqual(self.request("POST", "/v1/input/text",
                                          {"terminal_id": "term_aaa2", "text": "n%d" % i})[0], 200)
        self.clock.t = start + 12.5
        self.assert_429("POST", "/v1/input/text", {"terminal_id": "term_aaa2", "text": "x"}, 48)
        self.assert_429("POST", "/v1/input/keys", {"terminal_id": "term_aaa2", "keys": ["esc"]}, 48)
        assert_audit_unchanged(self, self.audit_lines())

    def test_approve(self):
        body = {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH}
        start = self.clock.t
        for _ in range(control.APPROVALS_PER_MIN):
            self.assertEqual(self.request("POST", "/v1/approve", body)[0], 202)
        self.clock.t = start + 0.2
        self.assert_429("POST", "/v1/approve", body, 60)          # ceil(59.8)
        assert_audit_unchanged(self, self.audit_lines())

    def test_lifecycle(self):
        start = self.clock.t
        for _ in range(lifecycle.LIFECYCLE_PER_MIN):
            self.assertEqual(self.request("POST", "/v1/departments/ops/stop", {})[0], 202)
        self.clock.t = start + 45
        self.assert_429("POST", "/v1/departments/ops/start", {}, 15)
        self.assert_429("POST", "/v1/departments/ops/stop", {}, 15)
        self.assert_429("POST", "/v1/sessions/term_aaa2/stop", {}, 15)
        self.assertEqual(self.runner.calls, [])
        assert_audit_unchanged(self, self.audit_lines())

    def test_waiting_answer(self):
        path = "/v1/waiting/%s/answer" % ap2.WAITING_ID
        start = self.clock.t
        for _ in range(wa.ANSWERS_PER_MIN):
            self.assertNotEqual(self.request("POST", path, {"answer": "A"})[0], 429)
        self.clock.t = start + 1
        self.assert_429("POST", path, {"answer": "A"}, 59)
        assert_audit_unchanged(self, self.audit_lines())


if __name__ == "__main__":
    unittest.main()
