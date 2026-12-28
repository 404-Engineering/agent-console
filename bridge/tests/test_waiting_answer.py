"""waiting_answer.py: answering a waiting item (C4). Temp folders and the fake herdr only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import copy
import os
import shutil
import stat
import tempfile
import threading
import unittest
from datetime import timezone

from console_bridge import waiting_answer as wa
from console_bridge.audit import AuditError, AuditLog
from console_bridge.control import Controller
from console_bridge.herdr_client import HerdrClient
from console_bridge.readers import waiting as waiting_reader

from tests.test_control import (DEPTS, IDLE, MAC_CALLER, PERM, Clock, FakeNotifier, make_snapshot,
                                set_status)
from tests.test_herdr_input import InputFakeHerdr

ITEM_ID = "2026-12-16-workshop-001"
ITEM = (
    "---\n"
    "id: 2026-12-16-workshop-001\n"
    "status: open            # open | answered | withdrawn\n"
    "kind: decision          # question | decision | approval | fyi\n"
    "from: workshop       # department\n"
    "session: linux/term_aaa2\n"
    "created: 2026-12-16T14:05\n"
    "options: [A, B]         # optional\n"
    "answer:                 # filled by the app\n"
    "answered_at:\n"
    "answered_by:            # device name\n"
    "---\n"
    "The question in plain words, with the recommendation.\n"
    "\n"
    "  Indented line with trailing spaces   \n"
    "# a heading in the body, not front matter\n"
    "status: open\n"
    "last line without newline"
)


def item_text(**changes):
    """ITEM with front-matter lines replaced: key=None drops the line, key=value sets it."""
    out = []
    head, _, body = ITEM.partition("\n---\n")
    for line in head.split("\n"):
        key = line.split(":", 1)[0]
        if key in changes:
            if changes[key] is not None:
                out.append("%s: %s" % (key, changes[key]))
            continue
        out.append(line)
    extra = [k for k in changes if k not in [l.split(":", 1)[0] for l in head.split("\n")]]
    for k in extra:
        out.append("%s: %s" % (k, changes[k]))
    return "\n".join(out) + "\n---\n" + body


class WatchingAudit:
    """Records each line with the waiting file's bytes at the moment it was written."""

    def __init__(self, inner, path_fn, fake=None):
        self.inner, self.path_fn, self.fake = inner, path_fn, fake
        self.lines = []
        self.fail_when = lambda rec: False
        self.hook = lambda rec: None

    def append(self, rec):
        if self.fail_when(rec):
            raise AuditError("disk full")
        try:
            with open(self.path_fn(), "rb") as f:
                snapshot = f.read()
        except OSError:
            snapshot = None
        self.lines.append((dict(rec), snapshot))
        self.hook(rec)
        return self.inner.append(rec)

    def results(self, event="waiting"):
        return [(r.get("action"), r.get("result")) for r, _ in self.lines if r.get("event") == event]


class AnswerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="c4-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.folder = os.path.join(self.tmp, "agents", "waiting")
        os.makedirs(self.folder)
        self.path = os.path.join(self.folder, "eng-001.md")
        self.write(ITEM)
        self.snap = make_snapshot()
        self.fake = InputFakeHerdr(self.snap, screens={"w2:p1": PERM, "w1:p2": IDLE})
        self.addCleanup(self.fake.kill)
        self.clock = Clock()
        self.audit = WatchingAudit(AuditLog(os.path.join(self.tmp, "audit")), lambda: self.path)
        self.ctl = Controller("linux", self.audit, HerdrClient(self.fake.path, timeout=2),
                              lambda: list(DEPTS), FakeNotifier(), herdr_socket=self.fake.path,
                              clock=self.clock, push_async=False, input_timeout=2)
        self.changes = 0
        self.ans = wa.WaitingAnswerer(self.folder, self.audit, "linux", controller=self.ctl,
                                      clock=self.clock, tz=timezone.utc,
                                      on_change=self._changed)

    def _changed(self):
        self.changes += 1

    def write(self, text, path=None, mode=0o644):
        p = path or self.path
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.chmod(p, mode)

    def read(self, path=None):
        with open(path or self.path, "rb") as f:
            return f.read()

    def answer(self, answer="A", item_id=ITEM_ID, caller=MAC_CALLER, **body):
        b = {"answer": answer}
        b.update(body)
        return self.ans.answer(caller, item_id, b)

    def assertRefused(self, result, status, code):
        st, body = result
        self.assertEqual((st, body.get("code")), (status, code), body)


# ------------------------------------------------------------------ the answer itself
class AnswerTest(AnswerCase):
    def test_valid_answer_writes_front_matter(self):
        st, body = self.answer("A")
        self.assertEqual(st, 200, body)
        self.assertTrue(body["answered"])
        self.assertIsNone(body["tell"])
        item = waiting_reader.parse_item(self.read().decode())
        self.assertEqual((item.status, item.answer, item.answered_by), ("answered", "A", "Mac"))
        self.assertEqual(item.answered_at, "2026-12-18T15:00:00+00:00")
        self.assertEqual(body["item"]["status"], "answered")
        open_items, problems = waiting_reader.read_waiting(self.folder)
        self.assertEqual((open_items, problems), ([], []))
        self.assertEqual(self.changes, 1)

    def test_every_other_byte_is_kept(self):
        self.answer("B")
        old, new = ITEM.split("\n"), self.read().decode().split("\n")
        self.assertEqual(len(old), len(new))
        changed = [(o, n) for o, n in zip(old, new) if o != n]
        self.assertEqual(changed, [
            ("status: open            # open | answered | withdrawn",
             "status: answered            # open | answered | withdrawn"),
            ("answer:                 # filled by the app", "answer: B                 # filled by the app"),
            ("answered_at:", "answered_at: 2026-12-18T15:00:00+00:00"),
            ("answered_by:            # device name", "answered_by: Mac            # device name"),
        ])
        # the body, byte for byte (including the body's own "status: open" line)
        self.assertEqual(self.read().split(b"\n---\n", 1)[1], ITEM.encode().split(b"\n---\n", 1)[1])

    def test_crlf_and_missing_keys(self):
        text = item_text(answer=None, answered_at=None, answered_by=None).replace("\n", "\r\n")
        self.write(text)
        self.assertEqual(self.answer("A")[0], 200)
        new = self.read().decode()
        self.assertNotIn("\n", new.replace("\r\n", ""))           # still CRLF everywhere
        head, body = new.split("\r\n---\r\n", 1)
        self.assertTrue(head.endswith("answer: A\r\nanswered_at: 2026-12-18T15:00:00+00:00\r\n"
                                      "answered_by: Mac"))
        self.assertEqual(body, text.split("\r\n---\r\n", 1)[1])

    def test_mode_preserved_and_no_temp_left(self):
        os.chmod(self.path, 0o640)
        self.assertEqual(self.answer("A")[0], 200)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)
        self.assertEqual(os.listdir(self.folder), ["eng-001.md"])

    def test_options_enforced(self):
        self.assertRefused(self.answer("C"), 422, "not_an_option")
        self.assertIn(b"status: open", self.read())
        st, body = self.answer("b")                       # case-insensitive, stored as spelled
        self.assertEqual(st, 200, body)
        self.assertEqual(waiting_reader.parse_item(self.read().decode()).answer, "B")

    def test_free_text(self):
        self.write(item_text(free_text="true"))
        st, body = self.answer("Neither, do C instead")
        self.assertEqual(st, 200, body)
        self.assertTrue(body["item"]["free_text"])
        item = waiting_reader.parse_item(self.read().decode())
        self.assertEqual((item.answer, item.extra), ("Neither, do C instead", {"free_text": "true"}))

    def test_free_text_false_is_default_and_explicit(self):
        self.write(item_text(free_text="false"))
        self.assertRefused(self.answer("C"), 422, "not_an_option")

    def test_no_options_any_text(self):
        self.write(item_text(options=None, kind="question"))
        self.assertEqual(self.answer("Yes, go ahead.")[0], 200)

    def test_values_that_need_quoting_round_trip(self):
        for i, text in enumerate(['[not a list]', '"quoted"', "'single'"]):
            self.write(item_text(options=None, id="q-%d" % i))
            st, body = self.answer(text, item_id="q-%d" % i)
            self.assertEqual(st, 200, body)
            self.assertEqual(waiting_reader.parse_item(self.read().decode()).answer, text)

    def test_bad_answers(self):
        self.write(item_text(options=None))
        for text, code in [("", "bad_request"), ("   ", "bad_request"), ("two\nlines", "bad_answer"),
                           ("tab\there", "bad_answer"), ("see # this", "bad_answer"),
                           ("#tag", "bad_answer"), ("word " * 201, "bad_answer")]:
            self.assertRefused(self.answer(text), 400, code)
        self.assertRefused(self.ans.answer(MAC_CALLER, ITEM_ID, {"answer": 5}), 400, "bad_request")
        self.assertEqual(self.read(), item_text(options=None).encode())

    def test_body_checks(self):
        self.assertRefused(self.answer("A", expected_status="answered"), 400, "bad_request")
        self.assertRefused(self.answer("A", tell_session="yes"), 400, "bad_request")
        self.assertEqual(self.read(), ITEM.encode())

    def test_secret_refused_and_cut_in_audit(self):
        self.write(item_text(options=None))
        secret = "sk-ant-api03-" + "x" * 40
        self.assertRefused(self.answer(secret), 422, "secret_text")
        self.assertIn(b"status: open", self.read())
        for rec, _ in self.audit.lines:
            self.assertNotIn("sk-ant", str(rec))

    def test_malformed_item(self):
        self.write(ITEM.replace("kind: decision", "kind: wish"))
        # a malformed file is not found by its front-matter id, only by its file name
        self.assertRefused(self.answer("A"), 404, "not_found")
        self.assertRefused(self.answer("A", item_id="eng-001"), 409, "malformed")

    def test_answered_by_is_the_device_name(self):
        from console_bridge.server import Caller
        caller = Caller(role="device", device_name="the owner's iPad #2", node="nIPAD1CNTRL",
                        node_name="ipad", user="user@example.com")
        self.assertEqual(self.answer("A", caller=caller)[0], 200)
        self.assertEqual(waiting_reader.parse_item(self.read().decode()).answered_by, "the owner's iPad 2")


# ------------------------------------------------------------------ ids, paths, symlinks
class PathTest(AnswerCase):
    def test_traversal_and_bad_ids(self):
        for bad in ["../eng-001", "..", "a/b", "/etc/passwd", ".hidden", "a\\b", "", "x" * 129,
                    "a..b", "eng-001.md/..", None, "%2e%2e"]:
            self.assertRefused(self.answer("A", item_id=bad), 400, "bad_id")
        self.assertEqual(self.read(), ITEM.encode())

    def test_unknown_id(self):
        self.assertRefused(self.answer("A", item_id="no-such-item"), 404, "not_found")

    def test_lookup_by_file_name(self):
        # a file whose front matter id differs from its name is found by its name too
        self.assertEqual(self.answer("A", item_id="eng-001")[0], 200)

    def test_file_outside_folder_is_never_reached(self):
        outside = os.path.join(self.tmp, "outside.md")
        self.write(item_text(id="outside"), path=outside)
        self.assertRefused(self.answer("A", item_id="outside"), 404, "not_found")
        self.assertIn(b"status: open", self.read(outside))

    def test_symlink_refused(self):
        outside = os.path.join(self.tmp, "target.md")
        self.write(item_text(id="linked"), path=outside)
        os.symlink(outside, os.path.join(self.folder, "linked.md"))
        self.assertRefused(self.answer("A", item_id="linked"), 409, "symlink")
        self.assertIn(b"status: open", self.read(outside))
        self.assertTrue(os.path.islink(os.path.join(self.folder, "linked.md")))

    def test_symlinked_folder_is_fine(self):
        real = os.path.join(self.tmp, "real-waiting")
        os.rename(self.folder, real)
        os.symlink(real, self.folder)
        self.path = os.path.join(real, "eng-001.md")
        self.assertEqual(self.answer("A")[0], 200)
        self.assertIn(b"status: answered", self.read())

    def test_duplicate_id_refused(self):
        self.write(ITEM, path=os.path.join(self.folder, "copy.md"))
        self.assertRefused(self.answer("A"), 409, "duplicate_id")

    def test_directory_named_like_item(self):
        os.mkdir(os.path.join(self.folder, "dir-item.md"))
        self.assertRefused(self.answer("A", item_id="dir-item"), 409, "not_regular_file")


# ------------------------------------------------------------------ compare-and-set, audit
class ConcurrencyAndAuditTest(AnswerCase):
    def test_second_answer_refused(self):
        self.assertEqual(self.answer("A")[0], 200)
        before = self.read()
        st, body = self.answer("B")
        self.assertEqual((st, body["code"], body["status"]), (409, "not_open", "answered"))
        self.assertEqual(self.read(), before)

    def test_concurrent_answers_one_wins(self):
        results = []
        barrier = threading.Barrier(4)

        def go(a):
            barrier.wait()
            results.append(self.answer(a)[0])
        threads = [threading.Thread(target=go, args=(a,)) for a in ("A", "B", "A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(sorted(results), [200, 409, 409, 409])

    def test_edit_during_answer_is_not_overwritten(self):
        other = ITEM.replace("status: open ", "status: withdrawn ")

        def hook(rec):
            if rec.get("result") == "answering":
                self.write(other)                     # someone else edits after our read
        self.audit.hook = hook
        self.assertRefused(self.answer("A"), 409, "changed")
        self.assertEqual(self.read(), other.encode())
        self.assertEqual(os.listdir(self.folder), ["eng-001.md"])

    def test_audit_line_before_write(self):
        self.assertEqual(self.answer("A")[0], 200)
        self.assertEqual(self.audit.results(), [("waiting_answer", "received"),
                                                ("waiting_answer", "answering"),
                                                ("waiting_answer", "answered")])
        (rec, at_write), = [(r, s) for r, s in self.audit.lines if r.get("result") == "answering"]
        self.assertEqual(at_write, ITEM.encode())          # the file was still unanswered
        self.assertEqual((rec["item"], rec["answer"], rec["device"], rec["file"]),
                         (ITEM_ID, "A", "Mac", "eng-001.md"))

    def test_audit_failure_blocks_write(self):
        self.audit.fail_when = lambda rec: rec.get("result") == "answering"
        self.assertEqual(self.answer("A"), (503, {"error": "unavailable"}))
        self.assertEqual(self.read(), ITEM.encode())
        self.assertEqual(self.changes, 0)

    def test_audit_down_at_start_blocks_everything(self):
        self.audit.fail_when = lambda rec: True
        self.assertEqual(self.answer("A")[0], 503)
        self.assertEqual(self.read(), ITEM.encode())

    def test_refusals_are_logged(self):
        self.answer("C")
        self.assertEqual(self.audit.results(), [("waiting_answer", "received"),
                                                ("waiting_answer", "refused")])

    def test_rate_limit(self):
        from console_bridge.control import RateLimiter
        self.ans._limit = RateLimiter(2)
        self.answer("word " * 300)                    # shape refusals don't count
        self.assertEqual(self.answer("A")[0], 200)
        self.assertRefused(self.answer("B"), 409, "not_open")
        self.assertRefused(self.answer("B"), 429, "rate_limited")


# ------------------------------------------------------------------ tell the session
class TellTest(AnswerCase):
    def test_tell_sent_to_idle_agent(self):
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["tell"]["sent"], body["tell"])
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {
            "target": "w1:p2", "text": "Owner answered %s: A" % ITEM_ID})])
        self.assertIn(b"status: answered", self.read())

    def test_tell_bare_terminal_id(self):
        self.write(item_text(session="term_aaa2"))
        st, body = self.answer("A", tell_session=True)
        self.assertTrue(body["tell"]["sent"], body)

    def test_tell_refused_when_busy_answer_kept(self):
        self.write(item_text(session="linux/term_aaa1"))     # working
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(st, 200)
        self.assertEqual((body["tell"]["sent"], body["tell"]["code"]), (False, "agent_busy"))
        self.assertEqual(self.fake.inputs(), [])
        self.assertIn(b"status: answered", self.read())

    def test_tell_refused_when_blocked(self):
        self.fake.snapshot = set_status(self.snap, "term_aaa2", "blocked")
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(body["tell"]["code"], "agent_blocked")
        self.assertEqual(self.fake.inputs(), [])

    def test_tell_refused_for_shell_and_sensitive(self):
        for i, (session, code) in enumerate([("linux/term_aaa3", "shell_pane"),
                                             ("linux/term_ttt1", "sensitive_pane"),
                                             ("linux/term_ttt2", "sensitive_pane")]):
            iid = "t-%d" % i
            self.write(item_text(session=session, id=iid))
            st, body = self.answer("A", item_id=iid, tell_session=True)
            self.assertEqual(st, 200, body)
            self.assertEqual((body["tell"]["sent"], body["tell"]["code"]), (False, code))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)

    def test_tell_sensitive_even_when_busy(self):
        self.fake.snapshot = set_status(self.snap, "term_ttt1", "working")
        self.write(item_text(session="linux/term_ttt1"))
        self.assertEqual(self.answer("A", tell_session=True)[1]["tell"]["code"], "sensitive_pane")

    def test_tell_other_server_unknown_pane_no_session(self):
        for i, (session, code) in enumerate([("mac/term_aaa2", "other_server"),
                                             ("linux/term_nope", "unknown_pane"),
                                             (None, "no_session")]):
            iid = "o-%d" % i
            self.write(item_text(session=session, id=iid))
            st, body = self.answer("A", item_id=iid, tell_session=True)
            self.assertEqual((st, body["tell"]["code"]), (200, code), body)
        self.assertEqual(self.fake.inputs(), [])

    def test_tell_race_makes_no_pending(self):
        # our check sees an idle agent; by C1's read the agent has gone (a shell, Tier 3).
        # AP2: C1's tier1_only refuses instead of opening a pending action.
        shell = copy.deepcopy(self.snap)
        shell["agents"] = [a for a in shell["agents"] if a["terminal_id"] != "term_aaa2"]
        for p in shell["panes"]:
            if p["terminal_id"] == "term_aaa2":
                p.pop("agent", None)
                p["agent_status"] = "unknown"
        self.fake.next_snapshots = [copy.deepcopy(self.snap), shell, shell]
        st, body = self.answer("A", tell_session=True)
        self.assertEqual(st, 200)
        self.assertEqual((body["tell"]["sent"], body["tell"]["code"]), (False, "needs_confirmation"))
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)
        refused = [l for l, _ in self.audit.lines if l.get("event") == "control"
                   and l.get("result") == "refused"]
        self.assertEqual([l["code"] for l in refused], ["not_tier1"])

    def test_audit_lines_carry_department_id(self):
        self.answer("A")
        lines = [l for l, _ in self.audit.lines if l.get("event") == "waiting"]
        self.assertTrue(lines)
        self.assertEqual(lines[0]["department_id"], None)          # 'received': item not read yet
        self.assertTrue(all(l["department_id"] == "workshop" for l in lines[1:]), lines)

    def test_tell_not_requested_sends_nothing(self):
        self.assertIsNone(self.answer("A")[1]["tell"])
        self.assertEqual(self.fake.inputs(), [])

    def test_no_tell_when_answer_refused(self):
        self.answer("C", tell_session=True)
        self.assertEqual(self.fake.inputs(), [])

    def test_no_controller(self):
        ans = wa.WaitingAnswerer(self.folder, self.audit, "linux", controller=None,
                                 clock=self.clock, tz=timezone.utc)
        st, body = ans.answer(MAC_CALLER, ITEM_ID, {"answer": "A", "tell_session": True})
        self.assertEqual((st, body["tell"]["code"]), (200, "control_unavailable"))


# ------------------------------------------------------------------ helpers
class HelperTest(unittest.TestCase):
    def test_update_front_matter_only_touches_named_keys(self):
        new = wa.update_front_matter(ITEM, {"status": "answered"})
        self.assertEqual(new, ITEM.replace("status: open            #", "status: answered            #", 1))

    def test_parse_bool(self):
        self.assertTrue(wa.parse_bool("true"))
        self.assertTrue(wa.parse_bool("Yes"))
        for v in ("false", "", None, ["true"], "maybe"):
            self.assertFalse(wa.parse_bool(v))

    def test_valid_id(self):
        self.assertTrue(wa.valid_id(ITEM_ID))
        self.assertFalse(wa.valid_id("a/../b"))


if __name__ == "__main__":
    unittest.main()
