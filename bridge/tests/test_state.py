import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import unittest

from console_bridge import state as st
from console_bridge.state import StateInput, derive_state

NOW = 10_000.0


def mk(status, **kw):
    return StateInput(herdr_status=status, now=NOW, **kw)


class RuleTests(unittest.TestCase):
    def test_rule1_exited_is_gone(self):
        d = derive_state(mk("working", exited=True))
        self.assertEqual((d.state, d.rule), (st.GONE, 1))

    def test_rule1_agent_unknown_is_gone(self):
        self.assertEqual(derive_state(mk("unknown", is_agent=True)).state, st.GONE)

    def test_plain_shell_unknown_is_idle(self):
        self.assertEqual(derive_state(mk("unknown", is_agent=False)).state, st.IDLE)

    def test_rule2_blocked_permission(self):
        d = derive_state(mk("blocked", prompt_kind=st.PERMISSION))
        self.assertEqual((d.state, d.rule), (st.BLOCKED_APPROVAL, 2))

    def test_rule3_blocked_question(self):
        d = derive_state(mk("blocked", prompt_kind=st.QUESTION))
        self.assertEqual((d.state, d.rule, d.may_be_waiting), (st.WAITING, 3, False))

    def test_rule3_blocked_unparsed_is_waiting(self):
        self.assertEqual(derive_state(mk("blocked")).state, st.WAITING)

    def test_rule3_open_waiting_item(self):
        d = derive_state(mk("idle", open_waiting_item=True))
        self.assertEqual((d.state, d.may_be_waiting), (st.WAITING, False))

    def test_rule3_heuristic_idle_question(self):
        d = derive_state(mk("idle", idle_question_shaped=True))
        self.assertEqual((d.state, d.may_be_waiting, d.rule), (st.WAITING, True, 3))

    def test_heuristic_only_for_idle(self):
        self.assertEqual(derive_state(mk("working", idle_question_shaped=True, last_output_at=NOW)).state, st.WORKING)
        self.assertEqual(derive_state(mk("done", idle_question_shaped=True)).state, st.DONE)

    def test_rule4_stalled_over_default_limit(self):
        d = derive_state(mk("working", last_output_at=NOW - 20 * 60 - 1))
        self.assertEqual((d.state, d.rule), (st.STALLED, 4))

    def test_rule4_exactly_at_limit_is_working(self):
        self.assertEqual(derive_state(mk("working", last_output_at=NOW - 20 * 60)).state, st.WORKING)

    def test_rule4_department_limit(self):
        inp = mk("working", last_output_at=NOW - 301, stall_limit_s=300)
        self.assertEqual(derive_state(inp).state, st.STALLED)
        inp = mk("working", last_output_at=NOW - 299, stall_limit_s=300)
        self.assertEqual(derive_state(inp).state, st.WORKING)

    def test_working_without_output_time_is_working(self):
        self.assertEqual(derive_state(mk("working")).state, st.WORKING)

    def test_rule5_working(self):
        d = derive_state(mk("working", last_output_at=NOW - 5))
        self.assertEqual((d.state, d.rule), (st.WORKING, 5))

    def test_rule6_done(self):
        d = derive_state(mk("done"))
        self.assertEqual((d.state, d.rule), (st.DONE, 6))

    def test_rule7_idle(self):
        d = derive_state(mk("idle"))
        self.assertEqual((d.state, d.rule), (st.IDLE, 7))

    def test_unknown_status_non_agent_is_idle(self):
        self.assertEqual(derive_state(mk("something-new")).state, st.IDLE)


class PriorityTests(unittest.TestCase):
    def test_gone_beats_blocked_permission(self):
        d = derive_state(mk("blocked", exited=True, prompt_kind=st.PERMISSION))
        self.assertEqual(d.state, st.GONE)

    def test_permission_beats_open_item(self):
        d = derive_state(mk("blocked", prompt_kind=st.PERMISSION, open_waiting_item=True))
        self.assertEqual(d.state, st.BLOCKED_APPROVAL)

    def test_waiting_item_beats_stalled(self):
        d = derive_state(mk("working", open_waiting_item=True, last_output_at=NOW - 99999))
        self.assertEqual(d.state, st.WAITING)

    def test_waiting_beats_working_and_done(self):
        self.assertEqual(derive_state(mk("done", open_waiting_item=True)).state, st.WAITING)

    def test_stalled_beats_working(self):
        self.assertEqual(derive_state(mk("working", last_output_at=0.0)).state, st.STALLED)

    def test_priority_tuple_order_matches_plan(self):
        self.assertEqual(st.PRIORITY, ("gone", "blocked_approval", "waiting", "stalled", "working", "done", "idle"))

    def test_worst_state(self):
        self.assertEqual(st.worst_state([st.IDLE, st.WORKING, st.WAITING]), st.WAITING)
        self.assertEqual(st.worst_state([]), st.IDLE)
        self.assertEqual(st.worst_state([st.DONE, st.GONE]), st.GONE)


class FlagTests(unittest.TestCase):
    def test_duplicate_same_session_two_live_panes(self):
        rows = [(("linux", "t1"), "uuid-a", True), (("linux", "t2"), "uuid-a", True), (("linux", "t3"), "uuid-b", True)]
        self.assertEqual(st.find_duplicates(rows), {("linux", "t1"), ("linux", "t2")})

    def test_duplicate_ignores_gone_panes(self):
        rows = [(("linux", "t1"), "uuid-a", True), (("linux", "t2"), "uuid-a", False)]
        self.assertEqual(st.find_duplicates(rows), set())

    def test_duplicate_ignores_missing_session(self):
        rows = [(("linux", "t1"), None, True), (("linux", "t2"), None, True)]
        self.assertEqual(st.find_duplicates(rows), set())

    def test_duplicate_across_servers(self):
        rows = [(("mac", "t1"), "uuid-a", True), (("linux", "t9"), "uuid-a", True)]
        self.assertEqual(len(st.find_duplicates(rows)), 2)

    def test_stale_when_unreachable(self):
        s = st.staleness(False, NOW - 120, NOW)
        self.assertTrue(s.stale)
        self.assertEqual(s.age_s, 120)

    def test_not_stale_when_reachable(self):
        s = st.staleness(True, NOW - 3, NOW)
        self.assertFalse(s.stale)

    def test_stale_never_seen(self):
        s = st.staleness(False, None, NOW)
        self.assertTrue(s.stale)
        self.assertIsNone(s.age_s)

    def test_stale_age_never_negative(self):
        self.assertEqual(st.staleness(False, NOW + 5, NOW).age_s, 0.0)


if __name__ == "__main__":
    unittest.main()
