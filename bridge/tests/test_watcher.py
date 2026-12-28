import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge import state as st
from console_bridge.alerts import AlertStore
from console_bridge.model import Session
from console_bridge.notify import DryRunNotifier
from console_bridge.readers.usage import UsageReading, UsageStatus
from console_bridge.watcher import (JobCondition, Snapshot, Watcher, evaluate, plan_pushes,
                                    CAP_COUNT, REMINDER_AFTER_S, SETTLE_S)


def sess(tid, state, dept="eng", server="linux", **kw):
    s = Session(server_id=server, terminal_id=tid, department_id=dept, agent="claude")
    s.state = state
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def usage(five=None, weekly=None, state="ok"):
    r = UsageReading(0.0, five, weekly, None, None, "test")
    hit = tuple(n for n, p, f in (("weekly", weekly, 85), ("five_hour", five, 80)) if p is not None and p >= f)
    return UsageStatus(state, r, 1.0, hit, bool(hit))


class FakeNotifier:
    def __init__(self, ok=True):
        self.sent = []
        self.ok = ok

    def send(self, server, title, priority, text, now=None):
        if self.ok:
            self.sent.append((server, title, priority, text))
        return self.ok


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "alerts.json")
        self.store = AlertStore(self.path)
        self.notifier = FakeNotifier()
        self.w = Watcher("linux", self.store, self.notifier)

    def snap(self, sessions=(), jobs=(), usage=None, sensitive=()):
        return Snapshot("linux", list(sessions), list(jobs), usage, sensitive)

    def tick(self, now, **kw):
        return self.w.tick(self.snap(**kw), now)

    def kinds(self):
        return sorted((a.kind, a.subject) for a in self.store.open_alerts())


class RuleTests(Base):
    def test_waiting_threshold_normal(self):
        s = [sess("t1", st.WAITING)]
        self.tick(1000, sessions=s)
        self.assertEqual(self.kinds(), [])
        self.tick(1000 + 299, sessions=s)
        self.assertEqual(self.kinds(), [])
        self.tick(1000 + 300, sessions=s)
        self.assertEqual(self.kinds(), [("question", "t1")])
        self.assertEqual(self.store.open_alerts()[0].severity, "normal")

    def test_waiting_threshold_sensitive_is_one_minute_and_urgent(self):
        s = [sess("t1", st.WAITING, dept="sensitive")]
        self.tick(1000, sessions=s, sensitive=["sensitive"])
        self.tick(1059, sessions=s, sensitive=["sensitive"])
        self.assertEqual(self.kinds(), [])
        self.tick(1060, sessions=s, sensitive=["sensitive"])
        self.assertEqual(self.kinds(), [("question", "t1")])
        self.assertEqual(self.store.open_alerts()[0].severity, "urgent")

    def test_blocked_approval_is_blocked_long(self):
        s = [sess("t1", st.BLOCKED_APPROVAL)]
        self.tick(0, sessions=s)
        self.tick(300, sessions=s)
        self.assertEqual(self.kinds(), [("blocked_long", "t1")])

    def test_waiting_clock_resets_when_state_leaves_waiting(self):
        self.tick(0, sessions=[sess("t1", st.WAITING)])
        self.tick(200, sessions=[sess("t1", st.WORKING)])
        self.tick(400, sessions=[sess("t1", st.WAITING)])
        self.tick(600, sessions=[sess("t1", st.WAITING)])   # only 200 s since it began again
        self.assertEqual(self.kinds(), [])

    def test_heuristic_may_be_waiting_does_not_alert(self):
        s = [sess("t1", st.WAITING, may_be_waiting=True)]
        self.tick(0, sessions=s)
        self.tick(10000, sessions=s)
        self.assertEqual(self.kinds(), [])

    def test_stalled_gone_duplicate(self):
        s = [sess("t1", st.STALLED), sess("t2", st.GONE),
             sess("t3", st.WORKING, duplicate=True, agent_session="uuid-1"),
             sess("t4", st.WORKING, duplicate=True, agent_session="uuid-1")]
        self.tick(0, sessions=s)
        self.assertEqual(self.kinds(), [("duplicate", "uuid-1"), ("gone", "t2"), ("stalled", "t1")])
        sev = {a.kind: a.severity for a in self.store.open_alerts()}
        self.assertEqual(sev, {"duplicate": "urgent", "gone": "urgent", "stalled": "normal"})

    def test_other_servers_sessions_ignored(self):
        self.tick(0, sessions=[sess("t1", st.GONE, server="mac")])
        self.assertEqual(self.kinds(), [])

    def test_jobs(self):
        jobs = [JobCondition("linux", "j-missed", "missed"), JobCondition("linux", "j-failed", "failed"),
                JobCondition("linux", "j-ok", "ok"), JobCondition("linux", "j-late", "late"),
                JobCondition("linux", "j-run", "running")]
        self.tick(0, jobs=jobs)
        self.assertEqual(self.kinds(), [("job_failed", "j-failed"), ("missed_job", "j-missed")])
        self.assertTrue(all(a.severity == "urgent" for a in self.store.open_alerts()))

    def test_late_job_alerts_only_for_sensitive(self):
        # "late" means it ran, after the grace. Plan section 6: for sensitive jobs that still alerts.
        late = JobCondition("linux", "j-late", "late", "ops", started=True)
        late_t = JobCondition("linux", "sensitive-close", "late", "sensitive", started=True)
        self.tick(0, jobs=[late, late_t], sensitive=["sensitive"])
        self.assertEqual(self.kinds(), [("missed_job", "sensitive-close")])

    def test_missed_alert_resolves_quietly_with_note_when_job_turns_up_late(self):
        seen = []
        self.w.on_resolved = lambda alert, note: seen.append((alert.kind, alert.subject, note))
        self.tick(0, jobs=[JobCondition("linux", "j1", "missed")])
        self.assertEqual(self.kinds(), [("missed_job", "j1")])
        self.tick(5, jobs=[JobCondition("linux", "j1", "late", started=True)])
        self.assertEqual(self.kinds(), [])
        self.assertEqual(seen, [("missed_job", "j1", "ran late")])
        a = self.store.get(("linux", "missed_job", "j1"))
        self.assertEqual(a.resolution_note, "ran late")
        self.assertEqual(self.notifier.sent, [])           # resolution is never pushed

    def test_missed_alert_resolving_otherwise_has_no_note(self):
        self.tick(0, jobs=[JobCondition("linux", "j1", "missed")])
        self.tick(5, jobs=[JobCondition("linux", "j1", "ok")])
        self.assertIsNone(self.store.get(("linux", "missed_job", "j1")).resolution_note)

    def test_hook_errors_are_swallowed(self):
        def boom(alert, note):
            raise RuntimeError("x")
        self.w.on_resolved = boom
        self.tick(0, jobs=[JobCondition("linux", "j1", "missed")])
        self.tick(5, jobs=[])
        self.assertEqual(self.kinds(), [])

    def test_usage_floor(self):
        self.tick(0, usage=usage(five=81, weekly=10))
        self.assertEqual(self.kinds(), [("usage_floor", "five_hour")])
        self.assertEqual(self.store.open_alerts()[0].severity, "normal")
        self.tick(10, usage=usage(five=81, weekly=90))
        self.assertEqual(self.kinds(), [("usage_floor", "five_hour"), ("usage_floor", "weekly")])

    def test_usage_stale_or_missing_keeps_alert_open(self):
        self.tick(0, usage=usage(weekly=90))
        self.tick(10, usage=usage(weekly=90, state="stale"))
        self.tick(20, usage=None)
        self.assertEqual(self.kinds(), [("usage_floor", "weekly")])
        self.tick(30, usage=usage(weekly=10))
        self.assertEqual(self.kinds(), [])

    def test_stale_session_data_keeps_alerts(self):
        self.tick(0, sessions=[sess("t1", st.GONE)])
        self.tick(10, sessions=[sess("t9", st.IDLE, stale=True)])
        self.assertEqual(self.kinds(), [("gone", "t1")])

    def test_unmanaged_kinds_are_left_alone(self):
        # server_down is managed since W2 (peers.py); resign_* kinds still belong to other steps.
        self.store.open("linux", "resign_failed", "ipad", "normal", 0)
        self.tick(10)
        self.assertEqual(self.kinds(), [("resign_failed", "ipad")])

    def test_evaluate_is_pure_about_time(self):
        ev = evaluate(self.snap(sessions=[sess("t1", st.GONE)]), 5, {})
        self.assertEqual([(c.kind, c.subject) for c in ev.conditions], [("gone", "t1")])


class PushTests(Base):
    def test_one_push_per_key_while_open(self):
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.assertEqual(self.notifier.sent, [])            # settling so a burst can group
        self.tick(SETTLE_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)
        for t in range(SETTLE_S + 15, SETTLE_S + 3000, 15):
            self.tick(t, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_push_content(self):
        s = [sess("t1", st.GONE, dept="workshop")]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        server, title, prio, text = self.notifier.sent[0]
        self.assertEqual((server, title, prio), ("linux", "Session gone", "urgent"))
        self.assertEqual(text, "linux: workshop: agent session gone")

    def test_normal_gets_default_priority(self):
        self.tick(0, sessions=[sess("t1", st.STALLED)])
        self.tick(SETTLE_S, sessions=[sess("t1", st.STALLED)])
        self.assertEqual(self.notifier.sent[0][2], "default")

    def test_resolve_is_not_pushed(self):
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        n = len(self.notifier.sent)
        self.tick(SETTLE_S + 15, sessions=[])
        self.assertEqual(self.kinds(), [])
        self.assertEqual(len(self.notifier.sent), n)
        self.assertEqual(len(self.store.recent(SETTLE_S + 15)), 1)

    def test_reminder_for_urgent_after_60_minutes_once(self):
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        self.tick(SETTLE_S + REMINDER_AFTER_S - 1, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)
        self.tick(SETTLE_S + REMINDER_AFTER_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertTrue(self.notifier.sent[1][1].startswith("Reminder"))
        self.tick(SETTLE_S + 3 * REMINDER_AFTER_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 2)

    def test_no_reminder_for_normal(self):
        s = [sess("t1", st.STALLED)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        self.tick(SETTLE_S + 5 * REMINDER_AFTER_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_acknowledged_gets_no_reminder(self):
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        self.store.acknowledge(("linux", "gone", "t1"), "iPhone")
        self.tick(SETTLE_S + 2 * REMINDER_AFTER_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_grouping_within_window(self):
        s = [sess("t%d" % i, st.GONE, dept="d%d" % (i % 2)) for i in range(10)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(self.notifier.sent[0][3], "linux: 10 sessions gone, 2 departments")
        self.assertEqual(self.notifier.sent[0][1], "10 alerts")
        self.assertTrue(all(a.push_count == 1 for a in self.store.open_alerts()))

    def test_alerts_more_than_two_minutes_apart_go_separately(self):
        self.tick(0, sessions=[sess("t1", st.GONE)])
        self.tick(SETTLE_S, sessions=[sess("t1", st.GONE)])
        s = [sess("t1", st.GONE), sess("t2", st.GONE)]
        self.tick(200, sessions=s)
        self.tick(200 + SETTLE_S, sessions=s)
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertIn("agent session gone", self.notifier.sent[1][3])

    def test_cap_folds_surplus_into_one_more_push(self):
        for i in range(9):
            self.store.open("linux", "gone", "t%d" % i, "urgent", i * 200, "x %d" % i)
        pushes = plan_pushes(self.store.open_alerts(), 2000, lambda s: 0)
        self.assertEqual(len(pushes), CAP_COUNT)
        self.assertEqual(pushes[-1].title, "and 4 more")
        self.assertEqual(len(pushes[-1].keys), 4)
        self.assertEqual(sum(len(p.keys) for p in pushes), 9)

    def test_cap_counts_recent_pushes_and_waits_when_full(self):
        for i in range(3):
            self.store.open("linux", "gone", "t%d" % i, "urgent", i * 200)
        self.assertEqual(plan_pushes(self.store.open_alerts(), 2000, lambda s: CAP_COUNT), [])
        one_left = plan_pushes(self.store.open_alerts(), 2000, lambda s: CAP_COUNT - 1)
        self.assertEqual([p.title for p in one_left], ["and 3 more"])
        two_left = plan_pushes(self.store.open_alerts(), 2000, lambda s: CAP_COUNT - 2)
        self.assertEqual(len(two_left), 2)
        self.assertEqual(two_left[1].title, "and 2 more")

    def test_cap_end_to_end_waits_then_sends(self):
        for i in range(8):
            self.store.open("linux", "gone", "t%d" % i, "urgent", i * 200, "x")
        s = [sess("t%d" % i, st.GONE) for i in range(8)]
        self.tick(2000, sessions=s)
        self.assertEqual(len(self.notifier.sent), CAP_COUNT)
        self.assertEqual(self.store.pushes_since("linux", 2000, 600), CAP_COUNT)
        self.assertEqual(self.store.open_alerts()[0].push_count, 1)
        self.assertTrue(all(a.push_count == 1 for a in self.store.open_alerts()))

    def test_cap_is_per_server(self):
        self.store.open("mac", "gone", "m1", "urgent", 0)
        pushes = plan_pushes(self.store.open_alerts(), 100, lambda s: CAP_COUNT if s == "linux" else 0)
        self.assertEqual(len(pushes), 1)

    def test_failed_send_is_retried_and_not_marked(self):
        self.notifier.ok = False
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        self.assertEqual(self.store.open_alerts()[0].push_count, 0)
        self.assertEqual(self.store.pushes_since("linux", SETTLE_S, 600), 0)
        self.notifier.ok = True
        self.tick(SETTLE_S + 15, sessions=s)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_secret_in_push_text_is_dropped(self):
        self.store.open("linux", "gone", "t1", "urgent", 0, "leaked sk-ant-api03-abcdef")
        pushes = plan_pushes(self.store.open_alerts(), 100, lambda s: 0)
        self.assertEqual(pushes[0].text, "linux")
        self.assertNotIn("sk-ant", json.dumps([p.__dict__ for p in pushes]))

    def test_persistence_across_restart(self):
        s = [sess("t1", st.GONE)]
        self.tick(0, sessions=s)
        self.tick(SETTLE_S, sessions=s)
        w2 = Watcher("linux", AlertStore(self.path), self.notifier)
        w2.tick(self.snap(sessions=s), SETTLE_S + 15)
        self.assertEqual(len(self.notifier.sent), 1)             # not pushed again
        w2.tick(self.snap(sessions=s), SETTLE_S + REMINDER_AFTER_S)
        self.assertEqual(len(self.notifier.sent), 2)             # reminder timing survived

    def test_dry_run_end_to_end(self):
        out = os.path.join(self.tmp.name, "dry.jsonl")
        w = Watcher("linux", self.store, DryRunNotifier(out))
        s = [sess("t1", st.GONE)]
        w.tick(self.snap(sessions=s), 0)
        w.tick(self.snap(sessions=s), SETTLE_S)
        with open(out) as f:
            lines = [json.loads(l) for l in f]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["priority"], "urgent")
        self.assertEqual(lines[0]["server"], "linux")

    def test_no_thread_or_io_at_import(self):
        import threading
        before = threading.active_count()
        import importlib
        import console_bridge.watcher as m
        importlib.reload(m)
        self.assertEqual(threading.active_count(), before)


if __name__ == "__main__":
    unittest.main()
