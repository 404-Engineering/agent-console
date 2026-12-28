import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import unittest

from console_bridge import graph as g
from console_bridge.model import Session, Workspace
from console_bridge.readers.departments import parse_departments
from tests.test_app_integration import AppCase

NOW = 1797595200.0
AGENTS = "/home/user/agents"
COORDINATOR_NODE_KEYS = {"state", "server_id", "terminal_id", "pane_id", "session_id"}


def depts_with_coordinator():
    return parse_departments({"departments": [
        {"id": "workshop", "name": "Workshop", "folder": "agents/workshop",
         "server_id": "linux", "workspaces": ["workshop"]},
        {"id": "coordinator", "name": "Coordinator", "folder": "agents/coordinator",
         "server_id": "linux", "workspaces": ["coordinator"]},
    ]})


def depts_without_coordinator():
    return parse_departments({"departments": [
        {"id": "workshop", "name": "Workshop", "folder": "agents/workshop",
         "server_id": "linux", "workspaces": ["workshop"]},
    ]})


WS = [Workspace(server_id="linux", workspace_id="w2", label="coordinator"),
      Workspace(server_id="linux", workspace_id="w1", label="workshop")]


def sess(tid, cwd, ws="w1", state="working", last=None, pane=None, exited=False):
    s = Session(server_id="linux", terminal_id=tid, pane_id=pane or ("w1:" + tid),
                workspace_id=ws, agent="claude", cwd=cwd, state=state, last_output_at=last)
    s.exited = exited
    return s


def build(sessions, departments=None, agents_root=AGENTS, workspaces=WS):
    return g.GraphBuilder().build(now=NOW, departments=departments or depts_with_coordinator(),
                                  sessions=sessions, workspaces=workspaces, agents_root=agents_root)


def out(graph):
    return graph.to_dict()


def coordinator_node(graph):
    return next(n for n in out(graph)["nodes"] if n["id"] == "coordinator")


def coordinator_edges(graph):
    return [e for e in out(graph)["edges"] if e["from"] == "coordinator" and e["kind"] == "has_session"]


class RuleATests(unittest.TestCase):
    """Rule (a): the session's department is `coordinator` (here, by its workspace label)."""

    def setUp(self):
        self.graph = build([sess("term_h1", "/home/user/elsewhere", ws="w2", state="blocked",
                                 pane="w2:p1", last=NOW - 60)])

    def test_coordinator_node_takes_session_fields(self):
        n = coordinator_node(self.graph)
        self.assertEqual(n, {"id": "coordinator", "kind": "coordinator", "label": "Coordinator", "source": "fixed",
                             "state": "blocked", "server_id": "linux", "terminal_id": "term_h1",
                             "pane_id": "w2:p1", "session_id": "session:linux:term_h1"})

    def test_has_session_edge_from_coordinator(self):
        e = coordinator_edges(self.graph)
        self.assertEqual([(x["to"], x["source"], x["confidence"]) for x in e],
                         [("session:linux:term_h1", "herdr", "reliable")])

    def test_rule_recorded_in_meta(self):
        self.assertEqual(out(self.graph)["meta"]["coordinator_session_rule"], "a")


class RuleBTests(unittest.TestCase):
    """Rule (b): no department `coordinator` match; the cwd is `<agents_root>/coordinator` or below it."""

    def test_cwd_below_coordinator_folder_matches(self):
        graph = build([sess("term_h2", AGENTS + "/coordinator/notes", state="idle", pane="w3:p1")],
                      departments=depts_without_coordinator(), workspaces=[])
        n = coordinator_node(graph)
        self.assertEqual((n["state"], n["terminal_id"], n["session_id"]),
                         ("idle", "term_h2", "session:linux:term_h2"))
        self.assertEqual(out(graph)["meta"]["coordinator_session_rule"], "b")
        self.assertEqual([e["to"] for e in coordinator_edges(graph)], ["session:linux:term_h2"])

    def test_coordinator_folder_itself_matches(self):
        graph = build([sess("term_h3", AGENTS + "/coordinator/", state="working")],
                      departments=depts_without_coordinator(), workspaces=[])
        self.assertEqual(coordinator_node(graph)["session_id"], "session:linux:term_h3")

    def test_sibling_folder_with_same_prefix_does_not_match(self):
        graph = build([sess("term_x", AGENTS + "/coordinator-old", state="working")],
                      departments=depts_without_coordinator(), workspaces=[])
        self.assertIsNone(coordinator_node(graph)["session_id"])

    def test_no_agents_root_means_no_cwd_rule(self):
        graph = build([sess("term_h2", AGENTS + "/coordinator/notes", state="idle")],
                      departments=depts_without_coordinator(), workspaces=[], agents_root=None)
        self.assertIsNone(coordinator_node(graph)["session_id"])

    def test_rule_a_beats_rule_b_even_when_b_is_more_recent(self):
        # term_b sits under agents/coordinator but its workspace label is `workshop`, which wins
        # over the cwd in match_department, so only rule (b) applies to it.
        graph = build([sess("term_a", "/home/user/elsewhere", ws="w2", last=NOW - 900, pane="w2:p1"),
                       sess("term_b", AGENTS + "/coordinator", ws="w1", last=NOW - 1, pane="w3:p1")])
        n = coordinator_node(graph)
        self.assertEqual((n["terminal_id"], out(graph)["meta"]["coordinator_session_rule"]), ("term_a", "a"))


class NoMatchTests(unittest.TestCase):
    def setUp(self):
        self.graph = build([sess("term_e1", AGENTS + "/workshop", ws="w1", state="working")])

    def test_coordinator_node_is_null_and_keeps_its_id(self):
        n = coordinator_node(self.graph)
        self.assertEqual(n["id"], "coordinator")
        self.assertEqual({k: n[k] for k in COORDINATOR_NODE_KEYS}, {k: None for k in COORDINATOR_NODE_KEYS})
        self.assertEqual(n["label"], "Coordinator")

    def test_no_has_session_edge_from_coordinator(self):
        self.assertEqual(coordinator_edges(self.graph), [])

    def test_rule_is_none_in_meta(self):
        self.assertIsNone(out(self.graph)["meta"]["coordinator_session_rule"])

    def test_exited_coordinator_session_does_not_match(self):
        graph = build([sess("term_h9", "/x", ws="w2", pane="w2:p9", exited=True)])
        self.assertIsNone(coordinator_node(graph)["session_id"])

    def test_no_sessions_at_all(self):
        graph = build([])
        self.assertIsNone(coordinator_node(graph)["state"])
        json.dumps(out(graph))


class TwoMatchTests(unittest.TestCase):
    def test_latest_activity_wins_within_a_rule(self):
        graph = build([sess("term_old", "/x", ws="w2", last=NOW - 500, pane="w2:p1"),
                       sess("term_new", "/x", ws="w2", last=NOW - 5, pane="w2:p2")])
        n = coordinator_node(graph)
        self.assertEqual((n["terminal_id"], n["pane_id"]), ("term_new", "w2:p2"))
        self.assertEqual(out(graph)["meta"]["coordinator_session_rule"], "a")

    def test_tie_goes_to_first_id(self):
        graph = build([sess("term_b", "/x", ws="w2", last=NOW - 5, pane="w2:p2"),
                       sess("term_a", "/x", ws="w2", last=NOW - 5, pane="w2:p1")])
        self.assertEqual(coordinator_node(graph)["session_id"], "session:linux:term_a")

    def test_no_activity_sorts_last(self):
        graph = build([sess("term_none", "/x", ws="w2", last=None, pane="w2:p2"),
                       sess("term_some", "/x", ws="w2", last=NOW - 900, pane="w2:p1")])
        self.assertEqual(coordinator_node(graph)["session_id"], "session:linux:term_some")

    def test_two_cwd_matches_pick_latest(self):
        graph = build([sess("term_c1", AGENTS + "/coordinator", last=NOW - 50, pane="w3:p1"),
                       sess("term_c2", AGENTS + "/coordinator/x", last=NOW - 10, pane="w3:p2")],
                      departments=depts_without_coordinator(), workspaces=[])
        self.assertEqual(coordinator_node(graph)["session_id"], "session:linux:term_c2")
        self.assertEqual(out(graph)["meta"]["coordinator_session_rule"], "b")


class RuntimeCoordinatorTests(AppCase):
    """Through the real Runtime (app.py) on loopback: the session list is replaced by one session
    whose cwd is <agents_root>/coordinator/notes, so only rule (b) can find Coordinator, and only if
    Runtime.graph() passes agents_root to the graph builder."""

    def setUp(self):
        super().setUp()
        coordinator_cwd = os.path.join(self.config.agents_root, "coordinator", "notes")
        self.rt.derive_sessions = lambda now=None: [
            sess("term_h1", coordinator_cwd, ws="w9", state="blocked", pane="w9:p1", last=NOW - 60)]

    def assert_coordinator(self, data):
        nodes = {n["id"]: n for n in data["nodes"]}
        self.assertEqual(nodes["coordinator"]["state"], "blocked")
        self.assertEqual(nodes["coordinator"]["session_id"], "session:linux:term_h1")
        self.assertEqual(nodes["coordinator"]["pane_id"], "w9:p1")
        self.assertEqual(data["meta"]["coordinator_session_rule"], "b")
        self.assertIn(("coordinator", "session:linux:term_h1", "has_session"),
                      [(e["from"], e["to"], e["kind"]) for e in data["edges"]])

    def test_runtime_graph_gives_coordinator_node_its_session(self):
        self.assert_coordinator(self.rt.graph())

    def test_v1_graph_route_gives_coordinator_node_its_session(self):
        status, body = self.get("/v1/graph")
        self.assertEqual(status, 200)
        self.assert_coordinator(body)


if __name__ == "__main__":
    unittest.main()
