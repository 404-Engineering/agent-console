"""lifecycle.py: department recipes and session stop on C1's pending/confirm.

Fake herdr (test_herdr_input.InputFakeHerdr) and a fake runner only: no recipe is ever run for
real. The real `subprocess_runner` is exercised only with harmless commands (echo, a short
Python) in a temporary folder.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest import mock

from console_bridge import control, lifecycle, proc_safety
from console_bridge.audit import AuditLog
from console_bridge.control import (DEPARTMENT_START, DEPARTMENT_STOP, EXIT_TEXT, SESSION_STOP,
                                    T2, T3, T3T, Controller, action_hash)
from console_bridge.herdr_client import HerdrClient
from console_bridge.herdr_input import INPUT_METHODS
from console_bridge.lifecycle import Lifecycle, RunResult
from console_bridge.readers.departments import Recipe, parse_departments

from tests.test_control import (MAC_CALLER, NOW, PHONE_CALLER, Clock, FakeNotifier,
                                RecordingAudit, drop_pane, make_snapshot, set_status)
from tests.test_herdr_input import InputFakeHerdr

HOME = "/home/user"

DEPT_DATA = {"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"], "start": ["herdr", "agent", "start", "eng", "--kind", "claude",
                                              "--pane", "w9:p1"]},
    {"id": "research", "name": "Research", "folder": "agents/research", "server_id": "linux",
     "workspaces": ["research"],
     "start": {"argv": ["./start-research.sh"], "allow_multiple": True}},
    {"id": "sensitive", "name": "Sensitive", "folder": "agents/sensitive", "server_id": "linux",
     "workspaces": ["sensitive"], "sensitive": True,
     "start": ["~/bin/sensitive-start", "--cwd", "~/agents/sensitive"],
     "stop": {"argv": ["~/bin/sensitive-stop"], "timeout_s": 30}},
    {"id": "ops", "name": "Ops", "folder": "agents/ops", "server_id": "linux",
     "workspaces": ["ops"], "start": ["~/bin/ops-start", "--label", "ops"],
     "stop": {"argv": ["~/bin/ops-stop"], "timeout_s": 30}},
    {"id": "mac-only", "name": "Mac only", "folder": "agents/mac-only", "server_id": "mac",
     "workspaces": ["mac-only"], "start": ["herdr", "agent", "start"]},
    {"id": "stringy", "name": "Stringy", "folder": "agents/stringy", "server_id": "linux",
     "workspaces": ["stringy"], "start": "herdr agent start x; rm -rf ~"},
    {"id": "nofolder", "name": "No folder", "folder": "agents/nofolder", "server_id": "linux",
     "workspaces": ["nofolder"], "start": ["true"]},
    {"id": "never", "name": "Never", "folder": "agents/never", "server_id": "linux",
     "workspaces": ["never"], "start": ["herdr", "server", "stop"]},
]}


class FakeRunner:
    """Records each call and how many `running` audit lines existed when it was called."""

    def __init__(self, audit):
        self.audit = audit
        self.calls = []
        self.result = RunResult(0, "started ops\nmore\n")
        self.raise_exc = None

    def __call__(self, argv, cwd, env, timeout):
        running = sum(1 for rec, _ in self.audit.lines if rec.get("result") == "running")
        self.calls.append({"argv": tuple(argv), "cwd": cwd, "env": dict(env), "timeout": timeout,
                           "running_lines": running})
        if self.raise_exc:
            raise self.raise_exc
        return self.result


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="c3-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.agents = os.path.join(self.tmp, "agents")
        for name in ("workshop", "research", "sensitive", "ops", "mac-only", "stringy", "never"):
            os.makedirs(os.path.join(self.agents, name))
        self.pause = os.path.join(self.tmp, "state", "usage-pause")
        self.depts = parse_departments(json.loads(json.dumps(DEPT_DATA)))
        self.fake = InputFakeHerdr(make_snapshot())
        self.addCleanup(self.fake.kill)
        self.audit = RecordingAudit(AuditLog(os.path.join(self.tmp, "audit")), self.fake)
        self.clock = Clock()
        self.notifier = FakeNotifier()
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: self.depts, self.notifier, herdr_socket=self.fake.path,
                              clock=self.clock, push_async=False)
        self.runner = FakeRunner(self.audit)
        self.lc = Lifecycle(self.ctl, "linux", lambda: self.depts, self.agents, self.pause,
                            self.notifier, runner=self.runner, clock=self.clock, home=HOME,
                            push_async=False)

    # helpers
    def start(self, dept, caller=MAC_CALLER):
        return self.lc.request_department(caller, dept, "start")

    def stop(self, dept, caller=MAC_CALLER):
        return self.lc.request_department(caller, dept, "stop")

    def confirm(self, pending, typed=None, caller=MAC_CALLER):
        body = {"id": pending["id"], "hash": pending["hash"]}
        if typed is not None:
            body["typed_name"] = typed
        return self.ctl.confirm(caller, body)

    def lines(self, event="lifecycle"):
        return [rec for rec, _ in self.audit.lines if rec.get("event") == event]

    def refused(self, resp, status, code):
        self.assertEqual(resp[0], status, resp)
        self.assertEqual(resp[1].get("code"), code, resp)


# ------------------------------------------------------------------ department start / stop
class DepartmentTest(LifecycleCase):
    def test_start_is_tier3_pending_then_runs_exact_argv(self):
        status, body = self.start("ops")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["action"], p["department_id"]), (T3, DEPARTMENT_START, "ops"))
        self.assertTrue(p["typed_name_required"])
        self.assertEqual(p["argv"], [HOME + "/bin/ops-start", "--label", "ops"])
        self.assertEqual(self.runner.calls, [])                  # nothing runs before confirm
        status, body = self.confirm(p, typed="ops")              # case-insensitive name
        self.assertEqual(status, 200, body)
        self.assertTrue(body["done"])
        self.assertEqual((body["exit_code"], body["output_first_line"]), (0, "started ops"))
        call = self.runner.calls[0]
        self.assertEqual(call["argv"], (HOME + "/bin/ops-start", "--label", "ops"))
        self.assertEqual(call["cwd"], os.path.join(self.agents, "ops"))
        self.assertEqual(call["timeout"], lifecycle.DEFAULT_TIMEOUT_S)
        self.assertLessEqual(set(call["env"]), {"PATH", "HOME", "LANG", "USER", "LOGNAME"})
        self.assertEqual(call["env"]["HOME"], HOME)
        self.assertEqual(call["running_lines"], 1)               # audit BEFORE acting
        results = [r["result"] for r in self.lines()]
        self.assertEqual(results, ["received", "pending", "running", "done"])
        done = self.lines()[-1]
        self.assertEqual((done["exit_code"], done["argv"][0], done["tier"]),
                         (0, HOME + "/bin/ops-start", T3))
        self.assertEqual(done["pending_id"], p["id"])
        self.assertEqual(self.fake.inputs(), [])                 # a recipe sends no herdr input

    def test_stop_uses_stop_recipe_and_its_timeout(self):
        status, body = self.stop("ops")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["pending"]["action"], DEPARTMENT_STOP)
        status, body = self.confirm(body["pending"], typed="Ops")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runner.calls[0]["argv"], (HOME + "/bin/ops-stop",))
        self.assertEqual(self.runner.calls[0]["timeout"], 30)

    def test_typed_name_required_and_pending_used_once(self):
        p = self.start("ops")[1]["pending"]
        self.refused(self.confirm(p), 409, "typed_name_wrong")
        self.refused(self.confirm(p, typed="Ops"), 404, "no_such_pending")    # used up
        p = self.start("ops")[1]["pending"]
        self.refused(self.confirm(p, typed="ops-x"), 409, "typed_name_wrong")
        self.assertEqual(self.runner.calls, [])

    def test_hash_covers_action_department_and_exact_argv(self):
        p = self.start("ops")[1]["pending"]
        argv = [HOME + "/bin/ops-start", "--label", "ops"]
        self.assertEqual(p["hash"], action_hash(DEPARTMENT_START, "linux", "",
                                                {"department": "ops", "argv": argv}))
        self.assertNotEqual(p["hash"], action_hash(DEPARTMENT_START, "linux", "",
                                                   {"department": "ops", "argv": argv + ["x"]}))
        self.assertNotEqual(p["hash"], action_hash(DEPARTMENT_STOP, "linux", "",
                                                   {"department": "ops", "argv": argv}))
        bad = dict(p, hash="0" * 64)
        self.refused(self.confirm(bad, typed="Ops"), 409, "hash_mismatch")
        self.assertEqual(self.runner.calls, [])

    def test_other_node_cannot_confirm(self):
        p = self.start("ops")[1]["pending"]
        self.refused(self.confirm(p, typed="Ops", caller=PHONE_CALLER), 404, "no_such_pending")
        self.assertEqual(self.ctl.pending_for(PHONE_CALLER)[1]["total"], 0)
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 1)
        self.assertEqual(self.confirm(p, typed="Ops")[0], 200)

    def test_expired(self):
        p = self.start("ops")[1]["pending"]
        self.clock.t += 61
        status, body = self.confirm(p, typed="Ops")     # C1 sweeps it first (404) or 410
        self.assertIn(status, (404, 410), body)
        self.assertEqual(self.runner.calls, [])

    def test_request_data_never_reaches_argv(self):
        for bad in ("ops; rm -rf ~", "../ops", "ops/../x", "OPS", "", None, 5, "-rf", "a" * 80):
            with self.subTest(dept=bad):
                self.refused(self.start(bad), 400, "bad_request")
        self.refused(self.lc.request_department(MAC_CALLER, "ops", "restart"), 400, "bad_request")
        self.refused(self.lc.request_department(MAC_CALLER, "ops", "run"), 400, "bad_request")
        p = self.start("ops")[1]["pending"]
        self.confirm(p, typed="Ops")
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.calls[0]["argv"], (HOME + "/bin/ops-start", "--label", "ops"))

    def test_refusals(self):
        self.refused(self.start("nope"), 404, "unknown_department")
        self.refused(self.start("mac-only"), 409, "wrong_server")
        self.refused(self.stop("workshop"), 409, "no_recipe")
        self.refused(self.start("stringy"), 409, "recipe_not_argv")
        self.refused(self.start("never"), 409, "recipe_refused")
        self.refused(self.start("nofolder"), 409, "no_folder")
        self.assertEqual(self.runner.calls, [])
        refusals = [r for r in self.lines() if r["result"] == "refused"]
        self.assertEqual(len(refusals), 6)

    def test_never_list_recipes(self):
        for argv in (["herdr", "server", "stop"], ["/home/user/.local/bin/herdr", "server",
                                                    "reload-config"],
                     ["herdr", "plugin", "link", "x"], ["herdr", "integration", "install", "x"],
                     ["herdr", "terminal", "attach", "t1", "--take" + "over"],
                     ["herdr", "pane", "edit-scrollback", "w1:p1"],
                     ["herdr", "--json", "server", "stop"]):
            with self.subTest(argv=argv):
                self.assertTrue(lifecycle.never_listed(tuple(argv)))
        for argv in (["herdr", "agent", "start", "x", "--kind", "claude", "--pane", "w1:p1"],
                     ["./start.sh"], ["herdr", "workspace", "create", "--label", "ops"]):
            with self.subTest(argv=argv):
                self.assertFalse(lifecycle.never_listed(tuple(argv)))

    def test_recipe_parts(self):
        self.assertEqual(lifecycle.recipe_parts(("a", "b")), (("a", "b"), False, 60.0))
        self.assertEqual(lifecycle.recipe_parts(Recipe(("a",), True, 5)), (("a",), True, 5.0))
        for bad, code in ((None, "no_recipe"), ("a b", "recipe_not_argv"), ((), "recipe_not_argv")):
            with self.subTest(recipe=bad):
                with self.assertRaises(lifecycle.Problem) as cm:
                    lifecycle.recipe_parts(bad)
                self.assertEqual(cm.exception.code, code)

    def test_expand_only_leading_tilde(self):
        self.assertEqual(lifecycle.expand_argv(("~/x", "~", "a~/b", "~root", "$HOME"), "/h"),
                         ("/h/x", "/h", "a~/b", "~root", "$HOME"))


class SensitiveTest(LifecycleCase):
    def test_sensitive_stop_is_3T_waits_5s_and_pushes(self):
        p = self.stop("sensitive")[1]["pending"]
        self.assertEqual(p["tier"], T3T)
        self.assertEqual(p["confirm_not_before"], NOW + 5)
        self.refused(self.confirm(p, typed="Sensitive"), 409, "too_early")   # used up
        p = self.stop("sensitive")[1]["pending"]
        self.clock.t += 6
        status, body = self.confirm(p, typed="Sensitive")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runner.calls[0]["argv"], (HOME + "/bin/sensitive-stop",))
        self.assertEqual(len(self.notifier.sent), 1)
        server, title, _prio, text = self.notifier.sent[0]
        self.assertEqual((server, title), ("linux", "Sensitive lifecycle action"))
        self.assertIn("Sensitive", text)
        self.assertIn("pushed", [r["result"] for r in self.lines() if r["action"] == "sensitive_push"])

    def test_sensitive_push_also_on_failure(self):
        self.runner.result = RunResult(3, "boom")
        p = self.stop("sensitive")[1]["pending"]
        self.clock.t += 6
        self.refused(self.confirm(p, typed="Sensitive"), 502, "recipe_failed")
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("failed", self.notifier.sent[0][3])

    def test_sensitive_start_duplicate_then_allowed(self):
        self.refused(self.start("sensitive"), 409, "duplicate")        # term_ttt1 is live
        self.fake.snapshot = drop_pane(self.fake.snapshot, "term_ttt1")
        p = self.start("sensitive")[1]["pending"]
        self.assertEqual(p["tier"], T3T)
        self.assertEqual(p["argv"], [HOME + "/bin/sensitive-start", "--cwd", HOME + "/agents/sensitive"])
        self.clock.t += 5
        self.assertEqual(self.confirm(p, typed="sensitive")[0], 200)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_non_sensitive_sends_no_push(self):
        p = self.start("ops")[1]["pending"]
        self.confirm(p, typed="Ops")
        self.assertEqual(self.notifier.sent, [])


class GuardTest(LifecycleCase):
    def set_pause(self):
        os.makedirs(os.path.dirname(self.pause), exist_ok=True)
        with open(self.pause, "w") as f:
            f.write('{"reason": "weekly floor"}')

    def test_pause_flag_refuses_start_not_stop(self):
        self.set_pause()
        self.refused(self.start("ops"), 409, "paused")
        status, body = self.stop("ops")
        self.assertEqual(status, 202, body)
        self.assertEqual(self.confirm(body["pending"], typed="Ops")[0], 200)
        self.assertEqual(self.runner.calls[0]["argv"], (HOME + "/bin/ops-stop",))
        # session stop also works while paused
        self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 202)

    def test_pause_set_between_request_and_confirm(self):
        p = self.start("ops")[1]["pending"]
        self.set_pause()
        self.refused(self.confirm(p, typed="Ops"), 409, "paused")
        self.assertEqual(self.runner.calls, [])

    def test_duplicate_live_session(self):
        status, body = self.start("workshop")
        self.refused((status, body), 409, "duplicate")
        self.assertEqual(body["live_terminal_ids"], ["term_aaa1", "term_aaa2"])
        # allow_multiple: research has a live (blocked) agent but may start another
        self.assertEqual(self.start("research")[0], 202)

    def test_duplicate_appearing_before_confirm(self):
        p = self.start("ops")[1]["pending"]
        snap = make_snapshot()
        snap["workspaces"].append({"workspace_id": "w5", "number": 5, "label": "ops"})
        snap["panes"].append({"pane_id": "w5:p1", "terminal_id": "term_ops1", "workspace_id": "w5",
                              "tab_id": "w5:t1", "cwd": "/home/user/agents/ops", "agent": "claude",
                              "agent_status": "working", "revision": 1})
        snap["agents"].append({"terminal_id": "term_ops1", "agent": "claude",
                               "agent_status": "working", "workspace_id": "w5", "pane_id": "w5:p1"})
        self.fake.snapshot = snap
        self.refused(self.confirm(p, typed="Ops"), 409, "duplicate")
        self.assertEqual(self.runner.calls, [])

    def test_shell_panes_and_gone_agents_are_not_duplicates(self):
        snap = make_snapshot()
        self.assertEqual(lifecycle.live_sessions(snap, "sensitive", self.depts), ["term_ttt1"])
        snap = set_status(snap, "term_ttt1", "unknown")
        self.assertEqual(lifecycle.live_sessions(snap, "sensitive", self.depts), [])

    def test_recipe_changed_before_confirm(self):
        p = self.start("ops")[1]["pending"]
        data = json.loads(json.dumps(DEPT_DATA))
        data["departments"][3]["start"] = ["~/bin/ops-start", "--label", "other"]
        self.depts = parse_departments(data)
        self.refused(self.confirm(p, typed="Ops"), 409, "state_changed")
        self.assertEqual(self.runner.calls, [])

    def test_department_moved_to_other_server_before_confirm(self):
        p = self.start("ops")[1]["pending"]
        data = json.loads(json.dumps(DEPT_DATA))
        data["departments"][3]["server_id"] = "mac"
        self.depts = parse_departments(data)
        self.refused(self.confirm(p, typed="Ops"), 409, "wrong_server")

    def test_one_run_per_department(self):
        p = self.start("ops")[1]["pending"]
        self.lc._running.add("ops")
        self.refused(self.confirm(p, typed="Ops"), 409, "busy")
        self.lc._running.clear()
        p = self.start("ops")[1]["pending"]
        self.assertEqual(self.confirm(p, typed="Ops")[0], 200)
        self.assertEqual(self.lc._running, set())                 # released after the run

    def test_rate_limit(self):
        for _ in range(lifecycle.LIFECYCLE_PER_MIN):
            self.assertEqual(self.stop("ops")[0], 202)
        self.refused(self.stop("ops"), 429, "rate_limited")
        self.assertEqual(self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[0], 429)
        self.assertEqual(self.stop("ops", caller=PHONE_CALLER)[0], 202)   # per device
        self.clock.t += 61
        self.assertEqual(self.stop("ops")[0], 202)

    def test_max_open_pendings_shared_with_control(self):
        self.lc._limit.limit = 100
        for _ in range(control.MAX_PENDING_PER_DEVICE):
            self.assertEqual(self.stop("ops")[0], 202)
        self.refused(self.stop("ops"), 429, "too_many_pending")


class RunOutcomeTest(LifecycleCase):
    def run_ops(self):
        p = self.start("ops")[1]["pending"]
        return self.confirm(p, typed="Ops")

    def test_timeout(self):
        self.runner.result = RunResult(-9, "", timed_out=True)
        status, body = self.run_ops()
        self.refused((status, body), 504, "recipe_timeout")
        self.assertEqual(self.lines()[-1]["result"], "timeout")

    def test_nonzero_exit(self):
        self.runner.result = RunResult(2, "\n  usage: ops-start [--label]\n")
        status, body = self.run_ops()
        self.refused((status, body), 502, "recipe_failed")
        self.assertEqual((body["exit_code"], body["output_first_line"]),
                         (2, "usage: ops-start [--label]"))
        last = self.lines()[-1]
        self.assertEqual((last["result"], last["exit_code"]), ("failed", 2))

    def test_could_not_start(self):
        self.runner.result = RunResult(None, "", error="FileNotFoundError")
        self.refused(self.run_ops(), 502, "recipe_failed")
        self.assertEqual(self.lines()[-1]["error"], "FileNotFoundError")

    def test_runner_exception_is_a_failure_and_releases(self):
        self.runner.raise_exc = RuntimeError("x")
        self.refused(self.run_ops(), 502, "recipe_failed")
        self.assertEqual(self.lc._running, set())

    def test_output_is_secret_cut(self):
        self.runner.result = RunResult(0, "token glpat-EXAMPLEEXAMPLEEXAMPLE1234 ok\n")
        status, body = self.run_ops()
        self.assertEqual(status, 200)
        self.assertNotIn("glpat-EXAMPLE", json.dumps(body))
        self.assertNotIn("glpat-EXAMPLE", json.dumps(self.lines()))

    def test_audit_failure_means_nothing_runs(self):
        p = self.start("ops")[1]["pending"]
        self.audit.fail_when = lambda rec: rec.get("result") == "running"
        self.assertEqual(self.confirm(p, typed="Ops"), (503, {"error": "unavailable"}))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.lc._running, set())

    def test_audit_failure_on_request_means_no_pending(self):
        self.audit.fail_when = lambda rec: True
        self.assertEqual(self.start("ops"), (503, {"error": "unavailable"}))
        self.audit.fail_when = lambda rec: False
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)

    def test_after_line_failure_does_not_hide_the_result(self):
        p = self.start("ops")[1]["pending"]
        self.audit.fail_when = lambda rec: rec.get("result") == "done"
        self.assertEqual(self.confirm(p, typed="Ops")[0], 200)
        self.assertEqual(len(self.runner.calls), 1)


# ------------------------------------------------------------------ one session
class SessionStopTest(LifecycleCase):
    def test_stop_idle_agent_is_tier2_and_sends_exit(self):
        status, body = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["action"], p["terminal_id"], p["text"]),
                         (T2, SESSION_STOP, "term_aaa2", EXIT_TEXT))
        self.assertFalse(p["typed_name_required"])
        self.assertEqual(self.fake.inputs(), [])
        status, body = self.confirm(p)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w1:p2", "text": "/exit"})])
        results = [r["result"] for r in self.lines() if r["action"] == SESSION_STOP]
        self.assertEqual(results, ["received", "pending", "sending", "sent"])
        sending = [(r, n) for r, n in self.audit.lines if r.get("result") == "sending"][0]
        self.assertEqual(sending[1], 0)                           # audit before the send
        self.assertEqual(self.runner.calls, [])

    def test_refusals(self):
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_aaa1"), 409, "agent_busy")
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_bbb1"), 409, "agent_blocked")
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_aaa3"), 409, "not_agent")
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_ccc1"), 409, "not_agent")
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_nope"), 404, "unknown_pane")
        self.refused(self.lc.request_session_stop(MAC_CALLER, "bad id;"), 400, "bad_request")
        self.refused(self.lc.request_session_stop(MAC_CALLER, None), 400, "bad_request")
        self.assertEqual(self.fake.inputs(), [])

    def test_agent_in_no_department_or_other_server(self):
        snap = make_snapshot()
        for rec in snap["panes"] + snap["agents"]:
            if rec["terminal_id"] == "term_aaa2":
                rec["cwd"] = "/home/user/elsewhere"
        snap["workspaces"][0]["label"] = "misc"
        self.fake.snapshot = snap
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_aaa2"), 409, "unknown_department")
        data = json.loads(json.dumps(DEPT_DATA))
        data["departments"][0]["server_id"] = "mac"
        self.depts = parse_departments(data)
        self.fake.snapshot = make_snapshot()
        self.refused(self.lc.request_session_stop(MAC_CALLER, "term_aaa2"), 409, "wrong_server")

    def test_sensitive_session_is_3T(self):
        p = self.lc.request_session_stop(MAC_CALLER, "term_ttt1")[1]["pending"]
        self.assertEqual(p["tier"], T3T)
        self.assertTrue(p["typed_name_required"])
        self.clock.t += 5
        self.refused(self.confirm(p, typed="nope"), 409, "typed_name_wrong")
        p = self.lc.request_session_stop(MAC_CALLER, "term_ttt1")[1]["pending"]
        self.clock.t += 5
        self.assertEqual(self.confirm(p, typed="Sensitive")[0], 200)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w4:p1", "text": "/exit"})])
        self.assertEqual(len(self.notifier.sent), 1)

    def test_sensitive_by_folder_in_another_workspace_is_3T(self):
        snap = make_snapshot()
        for rec in snap["panes"] + snap["agents"]:
            if rec["terminal_id"] == "term_aaa2":
                rec["cwd"] = "/home/user/agents/sensitive/scripts"
        self.fake.snapshot = snap
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.assertEqual((p["tier"], p["department_id"]), (T3T, "sensitive"))

    def test_pane_changed_before_confirm(self):
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.fake.snapshot = set_status(self.fake.snapshot, "term_aaa2", "working")
        self.refused(self.confirm(p), 409, "agent_busy")
        self.fake.snapshot = make_snapshot()
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.fake.snapshot = drop_pane(self.fake.snapshot, "term_aaa2")
        self.refused(self.confirm(p), 409, "pane_gone")
        self.fake.snapshot = make_snapshot()
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.fake.snapshot = set_status(self.fake.snapshot, "term_aaa2", "done")
        self.refused(self.confirm(p), 409, "state_changed")
        self.assertEqual(self.fake.inputs(), [])

    def test_audit_failure_means_nothing_sent(self):
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.audit.fail_when = lambda rec: rec.get("result") == "sending"
        self.assertEqual(self.confirm(p), (503, {"error": "unavailable"}))
        self.assertEqual(self.fake.inputs(), [])

    def test_herdr_refuses(self):
        self.fake.input_errors["agent.prompt"] = "agent_blocked"
        p = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")[1]["pending"]
        self.refused(self.confirm(p), 409, "herdr_refused")
        self.assertEqual(self.lines()[-1]["result"], "failed")


# ------------------------------------------------------------------ recipe shape (departments.py)
class RecipeShapeTest(unittest.TestCase):
    def one(self, **kw):
        d = {"id": "x", "name": "X", "folder": "agents/x", "server_id": "linux", "workspaces": ["x"]}
        d.update(kw)
        return {"departments": [d]}

    def test_object_form(self):
        dep = parse_departments(self.one(start={"argv": ["a", "b"], "allow_multiple": True,
                                                "timeout_s": 90}))[0]
        self.assertEqual(dep.start, Recipe(("a", "b"), True, 90))
        dep = parse_departments(self.one(stop={"argv": ["a"]}))[0]
        self.assertEqual(dep.stop, Recipe(("a",), False, None))

    def test_object_form_refusals(self):
        from console_bridge.readers.departments import DepartmentError
        for bad in ({}, {"argv": []}, {"argv": "a b"}, {"argv": ["a", 1]}, {"argv": ["a"], "x": 1},
                    {"argv": ["a"], "allow_multiple": "yes"}, {"argv": ["a"], "timeout_s": 0},
                    {"argv": ["a"], "timeout_s": 301}, {"argv": ["a"], "timeout_s": True},
                    {"argv": ["a"], "shell": True}):
            with self.subTest(recipe=bad):
                with self.assertRaises(DepartmentError):
                    parse_departments(self.one(start=bad))


# ------------------------------------------------------------------ the never list
def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class NeverListTest(unittest.TestCase):
    def test_input_client_allow_list_unchanged(self):
        self.assertEqual(INPUT_METHODS, frozenset({"pane.send_text", "pane.send_keys", "agent.prompt"}))

    def test_lifecycle_sends_only_the_fixed_exit_text(self):
        src = _read(lifecycle.__file__)
        self.assertNotIn("_input", src.replace("_input_", ""))    # no direct input client use
        self.assertEqual(EXIT_TEXT, "/exit")

    def test_no_shell_anywhere(self):
        for mod in (lifecycle,):
            src = _read(mod.__file__)
            self.assertNotIn("shell=True", src)
            self.assertNotIn("os.system", src)
            self.assertNotIn("shlex", src)

    def test_no_command_route(self):
        from console_bridge import routes_lifecycle
        src = _read(routes_lifecycle.__file__)
        self.assertEqual(src.count("router.add("), 3)


# ------------------------------------------------------------------ the real runner (harmless)
class SubprocessRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="c3run-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = lifecycle.minimal_env(self.tmp)

    def test_no_shell_arguments_are_literal(self):
        res = lifecycle.subprocess_runner(["/bin/echo", "$HOME; echo pwned `id`"], self.tmp,
                                          self.env, 10)
        self.assertEqual((res.exit_code, res.output), (0, "$HOME; echo pwned `id`\n"))

    def test_cwd_and_minimal_env(self):
        code = "import os, json; print(json.dumps([os.getcwd(), sorted(os.environ)]))"
        res = lifecycle.subprocess_runner([sys.executable, "-I", "-c", code], self.tmp, self.env, 10)
        cwd, keys = json.loads(res.output)
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(self.tmp))
        self.assertLessEqual(set(keys) - {"LC_CTYPE"}, {"PATH", "HOME", "LANG", "USER", "LOGNAME"})

    def test_exit_code_and_stdin_closed(self):
        code = "import sys; d = sys.stdin.read(); print('in=%r' % d); sys.exit(3)"
        res = lifecycle.subprocess_runner([sys.executable, "-I", "-c", code], self.tmp, self.env, 10)
        self.assertEqual((res.exit_code, res.output.strip()), (3, "in=''"))

    def test_timeout_kills(self):
        import time
        t0 = time.monotonic()
        res = lifecycle.subprocess_runner([sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                                          self.tmp, self.env, 1)
        self.assertTrue(res.timed_out)
        self.assertLess(time.monotonic() - t0, 10)

    def test_missing_program(self):
        res = lifecycle.subprocess_runner([os.path.join(self.tmp, "nope")], self.tmp, self.env, 5)
        self.assertEqual((res.exit_code, res.error), (None, "FileNotFoundError"))

    def test_popen_called_without_shell(self):
        # FX0: a mocked Popen gets a real BytesIO stdout, and must never reach a kill path.
        with mock.patch.object(lifecycle.subprocess, "Popen") as popen, \
                mock.patch.object(lifecycle, "_kill_group") as kill_group:
            popen.return_value.stdout = io.BytesIO(b"ok\n")
            popen.return_value.returncode = 0
            res = lifecycle.subprocess_runner(("a", "b"), self.tmp, self.env, 5)
        kill_group.assert_not_called()
        self.assertEqual((res.exit_code, res.output, res.timed_out), (0, "ok\n", False))
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["a", "b"])
        self.assertIs(kwargs["shell"], False)
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["cwd"], self.tmp)
        self.assertIs(kwargs["env"], self.env)
        # and the guarded helper refuses the mock outright (MagicMock pid: __index__ is 1)
        self.assertFalse(proc_safety.kill_child_group(popen.return_value, signal.SIGKILL))
        self.assertIn("not a real subprocess.Popen", proc_safety.refusals[-1])

    def test_mocked_popen_timeout_refuses_the_kill(self):
        # FX0: the incident path. wait times out, stdout never ends (a MagicMock read): the drain
        # stops on the non-bytes read and the group kill is refused, nothing is sent.
        with mock.patch.object(lifecycle.subprocess, "Popen") as popen:
            proc = popen.return_value
            proc.wait.side_effect = lifecycle.subprocess.TimeoutExpired("a", 1)
            proc.returncode = None
            before = len(proc_safety.refusals)
            res = lifecycle.subprocess_runner(("a",), self.tmp, self.env, 0.1)
        self.assertTrue(res.timed_out)
        self.assertIsNone(res.exit_code)
        self.assertGreater(len(proc_safety.refusals), before)
        self.assertIn("not a real subprocess.Popen", proc_safety.refusals[-1])

    def test_drain_stops_on_non_bytes_and_errors(self):
        keep = []
        lifecycle._drain(mock.MagicMock(), keep, 100)          # MagicMock read: stops at once
        self.assertEqual(keep, [])
        bad = mock.MagicMock()
        bad.read.side_effect = RuntimeError("boom")
        lifecycle._drain(bad, keep, 100)
        self.assertEqual(keep, [])
        lifecycle._drain(io.BytesIO(b"x" * 300), keep, 100)
        self.assertEqual(b"".join(keep), b"x" * 100)

    def test_output_is_capped(self):
        code = "print('x' * 200000)"
        res = lifecycle.subprocess_runner([sys.executable, "-I", "-c", code], self.tmp, self.env, 10)
        self.assertLessEqual(len(res.output), lifecycle.OUTPUT_MAX)

    def test_first_line(self):
        self.assertEqual(lifecycle.first_line("\n\n  hello \nworld"), "hello")
        self.assertEqual(lifecycle.first_line(""), "")
        self.assertEqual(len(lifecycle.first_line("y " * 1000)), lifecycle.FIRST_LINE_MAX)
        self.assertNotIn("sk-ant", lifecycle.first_line("key sk-ant-api03-EXAMPLEEXAMPLEEXAMPLE"))


if __name__ == "__main__":
    unittest.main()
