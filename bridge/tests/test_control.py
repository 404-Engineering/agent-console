"""control.py: tiers, pending/confirm, compare-and-send, rate limits, audit-first.

Uses only the fake herdr (tests/fake_herdr.py, extended in test_herdr_input.InputFakeHerdr)
on a temporary socket. Nothing here can reach the real herdr.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import copy
import json
import os
import shutil
import tempfile
import unittest

from console_bridge import control, prompt_parse
from console_bridge.audit import AuditError, AuditLog
from console_bridge.control import (APPROVE, KEYS, TEXT, T1, T2, T3, T3T, Controller, PaneView,
                                    decide_tier)
from console_bridge.herdr_client import HerdrClient
from console_bridge.model import Session
from console_bridge.readers.departments import parse_departments
from console_bridge.server import Caller

from tests.test_herdr_input import InputFakeHerdr

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures", "herdr")

OWNER = "user@example.com"
MAC = "nMAC1CNTRL"
IPHONE = "nIPHONE1CNTRL"
NOW = 1797606000.0

DEPTS = parse_departments({"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"]},
    {"id": "research", "name": "Research", "folder": "agents/research", "server_id": "linux",
     "workspaces": ["research"]},
    {"id": "sensitive", "name": "Sensitive", "folder": "agents/sensitive", "server_id": "linux",
     "workspaces": ["sensitive"], "sensitive": True},
]})


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


PERM = fixture("permission_bash.txt")
PERM_OTHER = fixture("permission_bash_other_command.txt")
IDLE = fixture("idle_plain.txt")
PERM_HASH = prompt_parse.parse_prompt(PERM).prompt_hash


def make_snapshot():
    """The B2 fixture plus a shell pane in workshop and a sensitive workspace (agent + shell)."""
    with open(os.path.join(FIX, "snapshot.json")) as f:
        snap = json.load(f)
    snap["workspaces"].append({"workspace_id": "w4", "number": 4, "label": "sensitive", "focused": False,
                               "pane_count": 2, "tab_count": 1, "agent_status": "idle"})
    snap["panes"] += [
        {"pane_id": "w1:p3", "terminal_id": "term_aaa3", "workspace_id": "w1", "tab_id": "w1:t1",
         "cwd": "/home/user/agents/workshop", "agent_status": "unknown", "revision": 1},
        {"pane_id": "w4:p1", "terminal_id": "term_ttt1", "workspace_id": "w4", "tab_id": "w4:t1",
         "cwd": "/home/user/agents/sensitive", "agent": "claude", "agent_status": "idle", "revision": 3},
        {"pane_id": "w4:p2", "terminal_id": "term_ttt2", "workspace_id": "w4", "tab_id": "w4:t1",
         "cwd": "/home/user/agents/sensitive", "agent_status": "unknown", "revision": 1},
    ]
    snap["agents"].append({"terminal_id": "term_ttt1", "agent": "claude", "agent_status": "idle",
                           "workspace_id": "w4", "tab_id": "w4:t1", "pane_id": "w4:p1", "revision": 3})
    return snap


def set_status(snap, terminal_id, status):
    snap = copy.deepcopy(snap)
    for rec in snap["panes"] + snap["agents"]:
        if rec.get("terminal_id") == terminal_id:
            rec["agent_status"] = status
    return snap


def drop_pane(snap, terminal_id):
    snap = copy.deepcopy(snap)
    snap["panes"] = [p for p in snap["panes"] if p["terminal_id"] != terminal_id]
    snap["agents"] = [a for a in snap["agents"] if a["terminal_id"] != terminal_id]
    return snap


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, server, title, priority, text, now=None):
        self.sent.append((server, title, priority, text))
        return True


class RecordingAudit:
    """AuditLog wrapper: records each line with how many inputs herdr had seen when it was written.

    `fail_when(rec)` -> True makes that append raise AuditError.
    """

    def __init__(self, inner, fake):
        self.inner, self.fake = inner, fake
        self.lines = []
        self.fail_when = lambda rec: False

    def append(self, rec):
        if self.fail_when(rec):
            raise AuditError("disk full")
        self.lines.append((dict(rec), len(self.fake.inputs())))
        return self.inner.append(rec)


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


MAC_CALLER = Caller(role="device", device_name="Mac", node=MAC, node_name="mac", user=OWNER)
PHONE_CALLER = Caller(role="device", device_name="iPhone", node=IPHONE, node_name="iphone", user=OWNER)


def view(**kw):
    base = dict(terminal_id="t", pane_id="w1:p1", workspace_id="w1", workspace_label="workshop",
                agent="claude", herdr_status="idle", cwd="/home/user/agents/workshop",
                foreground_cwd=None)
    base.update(kw)
    return PaneView(**base)


# ------------------------------------------------------------------ pure tier decision
class TierDecisionTest(unittest.TestCase):
    def check(self, action, v, tier=None, code=None, typed=None):
        d = decide_tier(action, v, DEPTS)
        if code:
            self.assertFalse(d.allowed, d)
            self.assertEqual(d.code, code)
        else:
            self.assertTrue(d.allowed, d)
            self.assertEqual(d.tier, tier)
            self.assertEqual(d.typed_name, typed)
        return d

    def test_agent_panes(self):
        self.check(TEXT, view(herdr_status="idle"), T1)
        self.check(TEXT, view(herdr_status="done"), T1)
        self.check(TEXT, view(herdr_status="working"), code="agent_busy")
        self.check(TEXT, view(herdr_status="unknown"), code="agent_busy")
        self.check(TEXT, view(herdr_status="blocked"), code="agent_blocked")
        for st in ("idle", "working", "blocked", "done"):
            self.check(KEYS, view(herdr_status=st), T2)
        self.check(APPROVE, view(herdr_status="blocked"), T2)
        self.check(APPROVE, view(herdr_status="idle"), code="not_blocked")
        self.check(APPROVE, view(herdr_status="working"), code="not_blocked")

    def test_shell_pane_is_tier_3_with_workspace_label(self):
        shell = view(agent=None, herdr_status="unknown")
        self.check(TEXT, shell, T3, typed="workshop")
        self.check(KEYS, shell, T3, typed="workshop")
        self.check(APPROVE, shell, code="not_agent")

    def test_sensitive_is_3T_whatever_the_pane(self):
        agent = view(workspace_label="sensitive", cwd="/home/user/agents/sensitive")
        shell = view(workspace_label="sensitive", cwd="/home/user/agents/sensitive", agent=None,
                     herdr_status="unknown")
        d = self.check(TEXT, agent, T3T, typed="Sensitive")
        self.assertTrue(d.sensitive)
        self.check(KEYS, agent, T3T, typed="Sensitive")
        self.check(APPROVE, view(workspace_label="sensitive", herdr_status="blocked"), T3T, typed="Sensitive")
        self.check(TEXT, shell, T3T, typed="sensitive")
        self.check(KEYS, shell, T3T, typed="sensitive")
        # an agent in a sensitive workspace that is blocked still can't get composer text
        self.check(TEXT, view(workspace_label="sensitive", herdr_status="blocked"), code="agent_blocked")

    def test_sensitive_by_folder_even_in_another_workspace(self):
        v = view(workspace_label="workshop", cwd="/home/user/agents/sensitive/scripts")
        self.check(TEXT, v, T3T, typed="Sensitive")
        v = view(workspace_label="workshop", foreground_cwd="/home/user/agents/sensitive")
        self.check(KEYS, v, T3T, typed="Sensitive")

    def test_unknown(self):
        self.check(TEXT, None, code="unknown_pane")
        self.check(KEYS, view(workspace_label="keep-awake", cwd="/home/user"), code="unknown_department")
        self.check(TEXT, view(agent=None, workspace_label="keep-awake", cwd="/home/user"),
                   code="unknown_department")
        self.check("run", view(), code="bad_request")
        self.assertFalse(decide_tier(TEXT, view(), []).allowed)       # no mapping: nothing allowed

    def test_view_from_snapshot(self):
        snap = make_snapshot()
        v = control.view_from_snapshot(snap, "term_aaa2")
        self.assertEqual((v.pane_id, v.workspace_label, v.agent, v.herdr_status),
                         ("w1:p2", "workshop", "claude", "idle"))
        v = control.view_from_snapshot(snap, "term_ttt2")
        self.assertEqual((v.agent, v.workspace_label), (None, "sensitive"))
        self.assertIsNone(control.view_from_snapshot(snap, "term_nope"))


# ------------------------------------------------------------------ the controller
class ControllerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="c1-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.snap = make_snapshot()
        self.fake = InputFakeHerdr(self.snap, screens={"w2:p1": PERM, "w1:p2": IDLE})
        self.addCleanup(self.fake.kill)
        self.clock = Clock()
        self.audit = RecordingAudit(AuditLog(os.path.join(self.tmp, "audit")), self.fake)
        self.notifier = FakeNotifier()
        self.depts = list(DEPTS)
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: list(self.depts), self.notifier, herdr_socket=self.fake.path,
                              clock=self.clock, push_async=False, input_timeout=2)

    # helpers
    def text(self, tid, text, caller=MAC_CALLER):
        return self.ctl.request(caller, TEXT, {"terminal_id": tid, "text": text})

    def keys(self, tid, keys, caller=MAC_CALLER):
        return self.ctl.request(caller, KEYS, {"terminal_id": tid, "keys": keys})

    def approve(self, tid, option="1", prompt_hash=PERM_HASH, caller=MAC_CALLER):
        return self.ctl.request(caller, APPROVE, {"terminal_id": tid, "option": option,
                                                  "prompt_hash": prompt_hash})

    def confirm(self, pending, typed=None, caller=MAC_CALLER, hash=None):
        body = {"id": pending["id"], "hash": hash or pending["hash"]}
        if typed is not None:
            body["typed_name"] = typed
        return self.ctl.confirm(caller, body)

    def results(self):
        return [r.get("result") for r, _ in self.audit.lines]

    def last(self):
        return self.audit.lines[-1][0]

    def assertRefused(self, resp, status, code):
        self.assertEqual(resp[0], status, resp)
        self.assertEqual(resp[1].get("code"), code, resp)


class Tier1Test(ControllerCase):
    def test_text_to_idle_agent_is_sent_at_once(self):
        status, body = self.text("term_aaa2", "run the tests")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["sent"], body["tier"]), (True, T1))
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w1:p2", "text": "run the tests"})])
        self.assertEqual(self.results(), ["received", "sending", "sent"])
        sending = self.audit.lines[1][0]
        for key in ("device", "node", "user", "action", "server", "workspace", "terminal_id", "text",
                    "tier", "pending_id", "result"):
            self.assertIn(key, sending)
        self.assertEqual((sending["device"], sending["workspace"], sending["text"], sending["tier"]),
                         ("Mac", "workshop", "run the tests", T1))
        self.assertEqual(self.ctl.last_sent("term_aaa2")["text"], "run the tests")
        # compare-and-send: two fresh reads (decide, then re-read right before sending)
        self.assertEqual(self.fake.methods().count("session.snapshot"), 2)

    def test_state_changed_between_reads_is_refused(self):
        self.fake.next_snapshots = [self.snap, set_status(self.snap, "term_aaa2", "blocked")]
        self.assertRefused(self.text("term_aaa2", "hello"), 409, "state_changed")
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.last()["result"], "refused")

    def test_pane_gone_before_send(self):
        self.fake.next_snapshots = [self.snap, drop_pane(self.snap, "term_aaa2")]
        self.assertRefused(self.text("term_aaa2", "hello"), 409, "pane_gone")
        self.assertEqual(self.fake.inputs(), [])

    def test_text_to_working_or_blocked_agent_refused(self):
        self.assertRefused(self.text("term_aaa1", "hi"), 409, "agent_busy")
        self.assertRefused(self.text("term_bbb1", "hi"), 409, "agent_blocked")
        self.assertEqual(self.fake.inputs(), [])

    def test_herdr_agent_blocked_answer(self):
        self.fake.input_errors["agent.prompt"] = "agent_blocked"
        self.assertRefused(self.text("term_aaa2", "hi"), 409, "agent_blocked")
        self.assertEqual(self.results()[-1], "failed")
        self.assertIsNone(self.ctl.last_sent("term_aaa2"))

    def test_unknown_pane_and_department(self):
        self.assertRefused(self.text("term_nope", "hi"), 404, "unknown_pane")
        self.assertRefused(self.keys("term_ccc1", ["esc"]), 409, "unknown_department")
        self.assertRefused(self.text("bad id!", "hi"), 400, "bad_request")
        self.assertEqual(self.fake.inputs(), [])


class SecretAndShapeTest(ControllerCase):
    def test_secret_text_refused_first_and_cut_in_audit(self):
        secret = "use sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA now"
        self.assertRefused(self.text("term_aaa2", secret), 422, "secret_text")
        self.assertEqual(self.fake.inputs(), [])
        self.assertNotIn("session.snapshot", self.fake.methods())     # refused before any read
        raw = json.dumps([r for r, _ in self.audit.lines])
        self.assertNotIn("sk-ant-api03", raw)
        self.assertIn("[hidden]", self.last()["text"])
        self.assertEqual(self.last()["code"], "secret_text")

    def test_secret_shapes(self):
        for t in ("-----BEGIN OPENSSH PRIVATE KEY-----", "tskey-auth-kEXAMPLE",
                  "glpat-EXAMPLEEXAMPLEEXAMPLE", "password = hunter2hunter2",
                  "A" * 40):
            with self.subTest(t=t):
                self.assertRefused(self.text("term_aaa2", t), 422, "secret_text")
                self.assertNotIn(t, json.dumps(self.last()))
        self.assertEqual(self.fake.inputs(), [])

    def test_bad_shapes(self):
        self.assertRefused(self.text("term_aaa2", "a\x1bb"), 400, "bad_request")
        self.assertRefused(self.text("term_aaa2", ""), 400, "bad_request")
        self.assertRefused(self.text("term_aaa2", 5), 400, "bad_request")
        self.assertRefused(self.keys("term_aaa2", ["ctrl+z"]), 400, "bad_request")
        self.assertRefused(self.approve("term_bbb1", option="12"), 400, "bad_request")
        self.assertRefused(self.approve("term_bbb1", prompt_hash="abc"), 400, "bad_request")
        self.assertEqual(self.fake.inputs(), [])


class TwoStepTest(ControllerCase):
    def test_keys_to_agent_pending_then_confirm(self):
        status, body = self.keys("term_aaa1", ["esc"])
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["keys"], p["typed_name_required"]), (T2, ["esc"], False))
        self.assertEqual(p["expires_at"], NOW + 60)
        self.assertEqual(p["hash"], control.action_hash(KEYS, "linux", "term_aaa1", ["esc"]))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.results(), ["received", "pending"])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 1)
        self.assertEqual(self.ctl.pending_for(PHONE_CALLER)[1]["total"], 0)
        self.clock.t += 3
        status, body = self.confirm(p)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_keys", {"pane_id": "w1:p1", "keys": ["esc"]})])
        self.assertEqual(self.results()[-3:], ["received", "sending", "sent"])
        self.assertEqual(self.last()["pending_id"], p["id"])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)

    def test_approve_happy_path(self):
        status, body = self.approve("term_bbb1", "1")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["option"], p["prompt_hash"]), (T2, "1", PERM_HASH))
        self.assertEqual(p["hash"], control.action_hash(APPROVE, "linux", "term_bbb1", "1", PERM_HASH))
        self.assertIn("rm -rf /tmp/example-build", p["prompt_text"])
        status, body = self.confirm(p)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_keys", {"pane_id": "w2:p1", "keys": ["1"]})])
        sent = self.last()
        self.assertEqual((sent["result"], sent["prompt_hash"], sent["option"]), ("sent", PERM_HASH, "1"))
        self.assertIn("rm -rf /tmp/example-build", sent["prompt_text"])

    def test_shell_pane_tier3_needs_typed_label(self):
        status, body = self.text("term_aaa3", "ls -la")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["typed_name_required"]), (T3, True))
        self.assertRefused(self.confirm(p, typed="Engineeering"), 409, "typed_name_wrong")
        self.assertEqual(self.fake.inputs(), [])
        # used up by the wrong attempt
        self.assertRefused(self.confirm(p, typed="workshop"), 404, "no_such_pending")
        p = self.text("term_aaa3", "ls -la")[1]["pending"]
        self.assertRefused(self.confirm(p), 409, "typed_name_wrong")          # missing
        p = self.text("term_aaa3", "ls -la")[1]["pending"]
        status, body = self.confirm(p, typed=" Workshop ")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_text", {"pane_id": "w1:p3", "text": "ls -la"}),
                                              ("pane.send_keys", {"pane_id": "w1:p3", "keys": ["enter"]})])

    def test_sensitive_3T(self):
        status, body = self.text("term_ttt1", "check the open positions")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual((p["tier"], p["confirm_not_before"]), (T3T, NOW + 5))
        self.clock.t += 4.9
        self.assertRefused(self.confirm(p, typed="Sensitive"), 409, "too_early")
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.notifier.sent, [])
        p = self.text("term_ttt1", "check the open positions")[1]["pending"]
        self.clock.t += 5
        self.assertRefused(self.confirm(p, typed="Workshop"), 409, "typed_name_wrong")
        p = self.text("term_ttt1", "check the open positions\nsecond line")[1]["pending"]
        self.clock.t += 5
        status, body = self.confirm(p, typed="sensitive")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(),
                         [("agent.prompt", {"target": "w4:p1", "text": "check the open positions\nsecond line"})])
        self.assertEqual(len(self.notifier.sent), 1)
        server, title, prio, text = self.notifier.sent[0]
        self.assertEqual((server, title), ("linux", "Sensitive action sent"))
        self.assertIn("Mac", text)
        self.assertIn("check the open positions", text)
        self.assertNotIn("second line", text)
        self.assertEqual(self.last()["action"], "sensitive_push")
        self.assertEqual(self.last()["result"], "pushed")

    def test_sensitive_push_text_is_filtered(self):
        # passes the normal-strength refusal, but strict push filtering hides it
        slug = "deploy agent-console-c1-control-2026-12-18-abcdef"
        p = self.text("term_ttt1", slug)[1]["pending"]
        self.clock.t += 6
        self.assertEqual(self.confirm(p, typed="Sensitive")[0], 200)
        text = self.notifier.sent[0][3]
        self.assertNotIn("agent-console-c1-control", text)
        self.assertIn("(text hidden)", text)

    def test_sensitive_shell_keys(self):
        p = self.keys("term_ttt2", ["ctrl+c"])[1]["pending"]
        self.assertEqual(p["tier"], T3T)
        self.clock.t += 5
        self.assertRefused(self.confirm(p, typed="Research"), 409, "typed_name_wrong")
        p = self.keys("term_ttt2", ["ctrl+c"])[1]["pending"]
        self.clock.t += 5
        self.assertEqual(self.confirm(p, typed="sensitive")[0], 200)
        self.assertEqual(self.notifier.sent[0][3], "Mac sent to sensitive w4:p2: keys ctrl+c")


class ConfirmRefusalsTest(ControllerCase):
    def pending(self):
        status, body = self.keys("term_aaa1", ["ctrl+c"])
        self.assertEqual(status, 202, body)
        return body["pending"]

    def test_other_node_refused_and_not_used_up(self):
        p = self.pending()
        self.assertRefused(self.confirm(p, caller=PHONE_CALLER), 404, "no_such_pending")
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.confirm(p)[0], 200)

    def test_same_device_name_other_node_refused(self):
        p = self.pending()
        imposter = Caller(role="device", device_name="Mac", node="nOTHER1CNTRL", node_name="x", user=OWNER)
        self.assertRefused(self.confirm(p, caller=imposter), 404, "no_such_pending")

    def test_after_60_seconds(self):
        p = self.pending()
        self.clock.t += 60.5
        self.assertRefused(self.confirm(p), 404, "no_such_pending")     # swept first
        self.assertIn("expired", self.results())
        expired = [r for r, _ in self.audit.lines if r.get("result") == "expired"][0]
        self.assertEqual((expired["pending_id"], expired["device"]), (p["id"], "Mac"))
        self.assertEqual(self.fake.inputs(), [])

    def test_expired_at_confirm_time(self):
        p = self.pending()
        self.clock.t += 60.0001
        # bypass the sweep to check the confirm's own expiry check
        self.ctl.sweep = lambda now=None: None
        self.assertRefused(self.confirm(p), 410, "expired")
        self.assertEqual(self.fake.inputs(), [])

    def test_twice(self):
        p = self.pending()
        self.assertEqual(self.confirm(p)[0], 200)
        self.assertRefused(self.confirm(p), 404, "no_such_pending")
        self.assertEqual(len(self.fake.inputs()), 1)

    def test_wrong_hash_uses_it_up(self):
        p = self.pending()
        self.assertRefused(self.confirm(p, hash="0" * 64), 409, "hash_mismatch")
        self.assertRefused(self.confirm(p), 404, "no_such_pending")
        self.assertEqual(self.fake.inputs(), [])

    def test_unknown_id_and_bad_body(self):
        self.pending()
        self.assertRefused(self.ctl.confirm(MAC_CALLER, {"id": "nope", "hash": "x"}), 404, "no_such_pending")
        self.assertRefused(self.ctl.confirm(MAC_CALLER, {"id": 1, "hash": "x"}), 400, "bad_request")
        self.assertRefused(self.ctl.confirm(MAC_CALLER, {}), 400, "bad_request")

    def test_ids_are_random(self):
        ids = {self.pending()["id"] for _ in range(5)}
        self.assertEqual(len(ids), 5)
        self.assertTrue(all(len(i) >= 32 for i in ids))

    def test_state_changed_at_confirm(self):
        p = self.pending()
        self.fake.snapshot = set_status(self.snap, "term_aaa1", "idle")
        self.assertRefused(self.confirm(p), 409, "state_changed")
        self.assertEqual(self.fake.inputs(), [])

    def test_pane_gone_at_confirm(self):
        p = self.pending()
        self.fake.snapshot = drop_pane(self.snap, "term_aaa1")
        self.assertRefused(self.confirm(p), 409, "pane_gone")
        self.assertEqual(self.fake.inputs(), [])

    def test_became_sensitive_at_confirm(self):
        p = self.pending()
        snap = copy.deepcopy(self.snap)
        for w in snap["workspaces"]:
            if w["workspace_id"] == "w1":
                w["label"] = "sensitive-x"
        self.fake.snapshot = snap
        self.assertRefused(self.confirm(p), 409, "state_changed")

    def test_prompt_changed_at_confirm(self):
        p = self.approve("term_bbb1")[1]["pending"]
        self.fake.screens["w2:p1"] = PERM_OTHER
        resp = self.confirm(p)
        self.assertRefused(resp, 409, "prompt_changed")
        self.assertIn("rm -rf /home/user/important", resp[1]["prompt_card"]["text"])
        self.assertEqual(self.fake.inputs(), [])

    def test_prompt_gone_at_confirm(self):
        p = self.approve("term_bbb1")[1]["pending"]
        self.fake.screens["w2:p1"] = IDLE
        self.assertRefused(self.confirm(p), 409, "prompt_changed")
        self.assertEqual(self.fake.inputs(), [])

    def test_cursor_move_is_not_a_change(self):
        p = self.approve("term_bbb1")[1]["pending"]
        self.fake.screens["w2:p1"] = fixture("permission_bash_cursor_moved.txt")
        self.assertEqual(self.confirm(p)[0], 200)


class ApprovalRefusalsTest(ControllerCase):
    def test_prompt_hash_mismatch_at_request(self):
        resp = self.approve("term_bbb1", prompt_hash="a" * 64)
        self.assertRefused(resp, 409, "prompt_changed")
        self.assertEqual(resp[1]["prompt_card"]["prompt_hash"], PERM_HASH)

    def test_unparseable_prompt(self):
        self.fake.screens["w2:p1"] = "something odd on the screen\nno options here"
        self.assertRefused(self.approve("term_bbb1"), 409, "unparseable_prompt")
        self.assertEqual(self.fake.inputs(), [])

    def test_option_not_on_prompt(self):
        self.assertRefused(self.approve("term_bbb1", option="7"), 409, "unknown_option")

    def test_not_blocked(self):
        self.assertRefused(self.approve("term_aaa2"), 409, "not_blocked")


class RateLimitTest(ControllerCase):
    def test_30_inputs_a_minute(self):
        for i in range(30):
            self.assertEqual(self.text("term_aaa2", "n%d" % i)[0], 200)
        self.assertRefused(self.text("term_aaa2", "one more"), 429, "rate_limited")
        self.assertRefused(self.keys("term_aaa1", ["esc"]), 429, "rate_limited")
        self.assertEqual(self.text("term_aaa2", "other device", caller=PHONE_CALLER)[0], 200)
        self.clock.t += 60
        self.assertEqual(self.text("term_aaa2", "later")[0], 200)

    def test_3_approvals_a_minute(self):
        for _ in range(3):
            self.assertEqual(self.approve("term_bbb1")[0], 202)
        self.assertRefused(self.approve("term_bbb1"), 429, "rate_limited")
        self.clock.t += 61
        self.assertEqual(self.approve("term_bbb1")[0], 202)


class AuditFirstTest(ControllerCase):
    def test_every_audit_line_before_the_send(self):
        self.text("term_aaa2", "go")
        p = self.keys("term_aaa1", ["esc"])[1]["pending"]
        self.confirm(p)
        for rec, inputs_seen in self.audit.lines:
            if rec["result"] == "sending":
                # the "sending" line was on disk before herdr saw this input
                expected_before = 0 if rec["action"] == TEXT else 1
                self.assertEqual(inputs_seen, expected_before, rec)

    def test_audit_failure_blocks_the_send(self):
        self.audit.fail_when = lambda rec: rec.get("result") == "sending"
        self.assertEqual(self.text("term_aaa2", "go"), (503, {"error": "unavailable"}))
        p = None
        self.audit.fail_when = lambda rec: False
        p = self.keys("term_aaa1", ["esc"])[1]["pending"]
        self.audit.fail_when = lambda rec: rec.get("result") == "sending"
        self.assertEqual(self.confirm(p), (503, {"error": "unavailable"}))
        self.assertEqual(self.fake.inputs(), [])

    def test_audit_failure_on_request_line(self):
        self.audit.fail_when = lambda rec: True
        self.assertEqual(self.text("term_aaa2", "go"), (503, {"error": "unavailable"}))
        self.assertEqual(self.keys("term_aaa1", ["esc"]), (503, {"error": "unavailable"}))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.fake.requests, [])

    def test_audit_failure_on_pending_line_creates_nothing(self):
        self.audit.fail_when = lambda rec: rec.get("result") == "pending"
        self.assertEqual(self.keys("term_aaa1", ["esc"]), (503, {"error": "unavailable"}))
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)

    def test_audit_failure_after_send_does_not_undo(self):
        self.audit.fail_when = lambda rec: rec.get("result") == "sent"
        self.assertEqual(self.text("term_aaa2", "go")[0], 200)
        self.assertEqual(len(self.fake.inputs()), 1)


class LastSentAndMaskTest(ControllerCase):
    def test_last_sent_seeded_from_audit(self):
        self.text("term_aaa2", "first line\nsecond")
        p = self.keys("term_aaa1", ["esc", "enter"])[1]["pending"]
        self.confirm(p)
        seeded = control.seed_last_sent(os.path.join(self.tmp, "audit"))
        self.assertEqual(seeded["term_aaa2"]["text"], "first line")
        self.assertEqual(seeded["term_aaa1"]["text"], "keys: esc enter")
        self.assertEqual(seeded["term_aaa1"]["device"], "Mac")

    def test_prompt_card_masked_for_display_hash_raw(self):
        screen = PERM.replace("rm -rf /tmp/example-build                 ",
                              "curl -H 'x: glpat-EXAMPLEEXAMPLE1234' h ")
        card = prompt_parse.parse_prompt(screen).to_dict()
        s = Session("linux", "t", prompt_card=card)
        shown = s.to_dict()["prompt_card"]
        self.assertTrue(shown["secret_suspected"])
        self.assertNotIn("glpat", shown["text"])
        self.assertIn("[hidden]", shown["text"])
        self.assertEqual(shown["prompt_hash"], prompt_parse.prompt_hash(card["text"]))
        self.assertEqual(shown["prompt_hash"], card["prompt_hash"])
        self.assertIn("glpat", s.prompt_card["text"])             # the stored card stays raw
        plain = Session("linux", "t", prompt_card=prompt_parse.parse_prompt(PERM).to_dict()).to_dict()
        self.assertFalse(plain["prompt_card"]["secret_suspected"])
        self.assertEqual(plain["prompt_card"]["text"], prompt_parse.parse_prompt(PERM).text)

    def test_approve_a_prompt_holding_a_secret_works_and_audit_is_cut(self):
        screen = PERM.replace("rm -rf /tmp/example-build                 ",
                              "curl -H 'x: glpat-EXAMPLEEXAMPLE1234' h ")
        self.fake.screens["w2:p1"] = screen
        h = prompt_parse.parse_prompt(screen).prompt_hash
        status, body = self.approve("term_bbb1", prompt_hash=h)
        self.assertEqual(status, 202, body)
        self.assertNotIn("glpat", json.dumps(body))
        self.assertEqual(self.confirm(body["pending"])[0], 200)
        self.assertNotIn("glpat", json.dumps([r for r, _ in self.audit.lines]))

    def test_mask_whole_line_patterns(self):
        masked, hit = prompt_parse.mask_secrets("ok line\nexport password = hunter2hunter2\nend")
        self.assertTrue(hit)
        self.assertEqual(masked, "ok line\n[hidden]\nend")


if __name__ == "__main__":
    unittest.main()
