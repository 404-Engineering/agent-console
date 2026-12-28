import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import unittest
from datetime import timezone

from console_bridge import graph as g
from console_bridge import procinfo as pi
from console_bridge import spawns as sp
from console_bridge import transcripts as tr
from console_bridge.herdr_client import StateStore
from console_bridge.readers.departments import parse_departments
from console_bridge.readers.jobs import Job

HERE = os.path.dirname(__file__)
GFIX = os.path.join(HERE, "fixtures", "graph")
SESSION_PM1 = "11111111-1111-1111-1111-111111111111"   # pane w1:p1, term_aaa1, name "pm"
SESSION_PM2 = "22222222-2222-2222-2222-222222222222"   # pane w1:p2, term_aaa2
NOW = 1797595200.0                                      # 2026-12-18 12:00:00 UTC
H = 3600.0
T10 = 1797588000.0                                      # 10:00 UTC


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def make_store():
    with open(os.path.join(HERE, "fixtures", "herdr", "snapshot.json"), encoding="utf-8") as fh:
        snap = json.load(fh)
    store = StateStore("linux", clock=lambda: NOW)
    store.apply_snapshot(snap, now=NOW)
    return store


def departments():
    return parse_departments({"departments": [
        {"id": "workshop", "name": "Workshop", "folder": "agents/workshop",
         "server_id": "linux", "workspaces": ["workshop"]},
        {"id": "research", "name": "Research", "folder": "agents/research",
         "server_id": "linux", "workspaces": ["research"]},
    ]})


def ps_engineers():
    table = pi.parse_ps(read(os.path.join(GFIX, "ps_sample.txt")), tz=timezone.utc)
    panes = pi.pane_pid_map({"term_aaa1": {"shell_pid": 2100,
                                           "foreground_processes": [{"pid": 2110, "name": "claude"}]}})
    return pi.find_engineers(table, panes)


def tmeta(sid, cwd, first, last, engineer=None, brief=None, entry="sdk-cli", subs=()):
    return tr.SessionMeta(session_id=sid, project_dir="p", cwd=cwd, entrypoint=entry, first_ts=first,
                          last_ts=last, engineer_id=engineer, brief=brief, subagents=list(subs))


def build(store=None, **kw):
    store = store or make_store()
    args = dict(now=NOW, departments=departments(), sessions=store.sessions(),
                workspaces=store.workspaces(), servers=[store.server], local_server_id="linux")
    args.update(kw)
    return g.GraphBuilder().build(**args)


def edges_of(graph, **match):
    out = []
    for e in graph.to_dict()["edges"]:
        if all(e.get(k) == v for k, v in match.items()):
            out.append(e)
    return out


def node(graph, nid):
    return next((n for n in graph.to_dict()["nodes"] if n["id"] == nid), None)


class BaseNodesTests(unittest.TestCase):
    def setUp(self):
        self.graph = build()

    def test_node_kinds(self):
        counts = self.graph.to_dict()["counts"]["nodes"]
        self.assertEqual(counts, {"coordinator": 1, "department": 2, "session": 3, "server": 1})

    def test_shell_without_agent_or_department_skipped(self):
        self.assertIsNone(node(self.graph, "session:linux:term_ccc1"))

    def test_department_from_b4_matcher(self):
        self.assertEqual(node(self.graph, "session:linux:term_aaa1")["department_id"], "workshop")
        self.assertEqual(node(self.graph, "session:linux:term_bbb1")["department_id"], "research")

    def test_coordinator_routes_to_every_department_as_fixed(self):
        es = edges_of(self.graph, **{"from": "coordinator", "kind": "can_route_to"})
        self.assertEqual(sorted(e["to"] for e in es), ["dept:research", "dept:workshop"])
        self.assertTrue(all(e["source"] == "fixed" and e["confidence"] == "reliable" for e in es))

    def test_dept_session_and_runs_on(self):
        self.assertEqual(len(edges_of(self.graph, kind="has_session", source="herdr", confidence="reliable")), 3)
        self.assertEqual(len(edges_of(self.graph, kind="runs_on", to="server:linux", source="herdr")), 3)

    def test_first_seen_is_stable_across_builds(self):
        b = g.GraphBuilder()
        store = make_store()
        kw = dict(departments=departments(), sessions=store.sessions(), workspaces=store.workspaces())
        b.build(now=NOW, **kw)
        later = b.build(now=NOW + 500, **kw).to_dict()
        e = next(e for e in later["edges"] if e["kind"] == "can_route_to")
        self.assertEqual((e["first_seen"], e["last_seen"]), (NOW, NOW + 500))

    def test_json_ready(self):
        json.dumps(self.graph.to_dict())


class LivePsTests(unittest.TestCase):
    def setUp(self):
        self.graph = build(live_engineers=ps_engineers())

    def test_running_engineer_linked_to_pm_pane(self):
        n = node(self.graph, "engineer:B9:%d" % int(T10 + 5))
        self.assertEqual((n["state"], n["brief"], n["model"]), ("running", "example-graph", "claude-sonnet-5-5"))
        started = edges_of(self.graph, kind="started", to=n["id"])
        self.assertEqual([(e["from"], e["source"], e["confidence"]) for e in started],
                         [("session:linux:term_aaa1", "ps", "reliable")])
        back = edges_of(self.graph, kind="reports_to", **{"from": n["id"]})
        self.assertEqual([(e["to"], e["source"]) for e in back], [("session:linux:term_aaa1", "ps")])
        self.assertEqual(started[0]["last_seen"], NOW)

    def test_nested_engineer_reports_to_engineer(self):
        nested = edges_of(self.graph, kind="started", to="engineer:N1:%d" % int(T10 + 31))
        self.assertEqual(nested[0]["from"], "engineer:B9:%d" % int(T10 + 5))

    def test_shell_parent_still_links_to_pane(self):
        e = edges_of(self.graph, kind="started", to="engineer:Z9:%d" % int(T10 + 300))
        self.assertEqual(e[0]["from"], "session:linux:term_aaa1")

    def test_engineer_runs_on_local_server(self):
        self.assertEqual(len(edges_of(self.graph, kind="runs_on", to="server:linux", source="ps")), 3)

    def test_unlinked_live_engineer_has_no_pane_parent(self):
        table = pi.parse_ps(read(os.path.join(GFIX, "ps_sample.txt")), tz=timezone.utc)
        graph = build(live_engineers=pi.find_engineers(table, {}))
        parents = [e["from"] for e in edges_of(graph, kind="started", source="ps")]
        self.assertEqual(parents, ["engineer:B9:%d" % int(T10 + 5)])  # only the nested one


class SpawnsTests(unittest.TestCase):
    def load(self, text=None):
        if text is None:
            return sp.load_spawns(os.path.join(GFIX, "spawns_sample.jsonl"), "workshop")
        return sp.parse_spawns(text, "workshop")

    def test_finished_engineer_with_pane_parent(self):
        graph = build(spawns={"workshop": self.load()})
        n = node(graph, "engineer:E1:%d" % int(T10 - H))
        self.assertEqual((n["state"], n["exit_code"], n["report"]), ("finished", 0, "notes/example-report.md"))
        e = edges_of(graph, kind="started", to=n["id"])[0]
        self.assertEqual((e["from"], e["source"], e["confidence"]), ("session:linux:term_aaa1", "spawns", "reliable"))
        self.assertEqual((e["first_seen"], e["last_seen"]), (T10 - H, T10 - H + 1800))

    def test_parent_session_id_resolves(self):
        text = ('{"ts":"2026-12-18T10:00:00Z","machine":"linux","parent_session":"%s","child_id":"S1",'
                '"brief":"briefs/a.md"}\n' % SESSION_PM2)
        graph = build(spawns={"workshop": self.load(text)})
        self.assertEqual(edges_of(graph, kind="started", source="spawns")[0]["from"], "session:linux:term_aaa2")

    def test_lost_parent_falls_back_to_department_as_heuristic(self):
        graph = build(spawns={"workshop": self.load()})
        n = node(graph, "engineer:E3:%d" % int(T10))
        self.assertEqual(n["state"], "unknown")
        e = edges_of(graph, kind="started", to=n["id"])[0]
        self.assertEqual((e["from"], e["source"], e["confidence"]), ("dept:workshop", "spawns", "heuristic"))

    def test_job_fire_edge_from_spawn(self):
        job = Job(label="example.nightly", kind="systemd", schedule=None, next_expected_at=None, server_id="linux")
        graph = build(spawns={"workshop": self.load()}, jobs=[job])
        e = edges_of(graph, kind="job_fired", source="spawns")
        self.assertEqual([(x["from"], x["confidence"]) for x in e], [("job:linux:example.nightly", "reliable")])

    def test_job_without_known_job_node_gets_stub(self):
        graph = build(spawns={"workshop": self.load()})
        self.assertIsNotNone(node(graph, "job::example.nightly"))

    def test_malformed_counts_reported(self):
        graph = build(spawns={"workshop": self.load()})
        self.assertEqual(graph.meta["spawn_lines_malformed"], 2)
        self.assertEqual(graph.meta["spawn_exits_without_start"], 1)

    def test_spawns_override_ps_and_transcript_for_that_child(self):
        text = ('{"ts":"2026-12-18T10:00:05Z","machine":"linux","parent_session":"%s","child_id":"B9",'
                '"brief":"briefs/example-graph.md","pid":3001}\n' % SESSION_PM2)
        metas = [tmeta("s-b9", "/home/user/agents/workshop", T10 + 6, T10 + 900, "B9", "example-graph"),
                 tmeta(SESSION_PM1, "/home/user/agents/workshop", T10 - 7200, T10 + 3000, entry="cli")]
        graph = build(spawns={"workshop": self.load(text)}, live_engineers=ps_engineers(), transcripts=metas)
        engs = [n for n in graph.to_dict()["nodes"] if n["kind"] == "engineer" and n["engineer_id"] == "B9"]
        self.assertEqual(len(engs), 1)   # three sources, one node
        started = edges_of(graph, kind="started", to=engs[0]["id"])
        self.assertEqual([(e["from"], e["source"]) for e in started], [("session:linux:term_aaa2", "spawns")])
        self.assertEqual(engs[0]["state"], "running")
        self.assertEqual(engs[0]["session_id"], "s-b9")

    def test_spawn_with_job_and_no_parent(self):
        graph = build(spawns={"workshop": self.load()})
        e = edges_of(graph, kind="started", to="engineer:J1:%d" % int(T10 + 1800))
        self.assertEqual((e[0]["from"], e[0]["confidence"]), ("dept:workshop", "heuristic"))


class TranscriptTests(unittest.TestCase):
    CWD = "/home/user/agents/workshop"

    def metas(self):
        return [
            tmeta("done-1", self.CWD, T10 + 2400, T10 + 3000, "F1", "example-finished"),
            tmeta(SESSION_PM1, self.CWD, T10 - 7200, T10 + 7000, entry="cli"),
            tmeta(SESSION_PM2, self.CWD, T10 + 1800, T10 + 4000, entry="cli"),
        ]

    def test_finished_engineer_heuristic_parent(self):
        graph = build(transcripts=self.metas())
        n = node(graph, "engineer:F1:%d" % int(T10 + 2400))
        self.assertEqual((n["state"], n["ended"], n["department_id"]), ("finished", T10 + 3000, "workshop"))
        e = edges_of(graph, kind="started", to=n["id"])[0]
        self.assertEqual((e["from"], e["source"], e["confidence"]), ("session:linux:term_aaa2", "transcript", "heuristic"))
        self.assertEqual(e["candidates"], 2)
        self.assertEqual((e["first_seen"], e["last_seen"]), (T10 + 2400, T10 + 3000))

    def test_pm_without_pane_attaches_to_department(self):
        metas = [tmeta("done-1", self.CWD, T10 + 2400, T10 + 3000, "F1", "x"),
                 tmeta("dead-pm", self.CWD, T10, T10 + 4000, entry="cli")]
        e = edges_of(build(transcripts=metas), kind="started", source="transcript")[0]
        self.assertEqual((e["from"], e["confidence"]), ("dept:workshop", "heuristic"))

    def test_no_candidate_pm_uses_department(self):
        metas = [tmeta("done-1", self.CWD, T10 + 2400, T10 + 3000, "F1", "x")]
        e = edges_of(build(transcripts=metas), kind="started", source="transcript")[0]
        self.assertEqual(e["from"], "dept:workshop")

    def test_other_cwd_pm_is_not_a_candidate(self):
        metas = [tmeta("done-1", self.CWD, T10 + 2400, T10 + 3000, "F1", "x"),
                 tmeta(SESSION_PM2, "/home/user/elsewhere", T10, T10 + 4000, entry="cli")]
        e = edges_of(build(transcripts=metas), kind="started", source="transcript")[0]
        self.assertEqual(e["from"], "dept:workshop")

    def test_ps_beats_transcript_for_live_engineer(self):
        metas = self.metas() + [tmeta("s-b9", self.CWD, T10 + 6, T10 + 900, "B9", "example-graph")]
        graph = build(transcripts=metas, live_engineers=ps_engineers())
        b9 = next(n for n in graph.to_dict()["nodes"] if n["kind"] == "engineer" and n["engineer_id"] == "B9")
        e = edges_of(graph, kind="started", to=b9["id"])
        self.assertEqual([(x["from"], x["source"], x["confidence"]) for x in e],
                         [("session:linux:term_aaa1", "ps", "reliable")])

    def test_same_id_different_time_is_a_different_engineer(self):
        metas = [tmeta("a", self.CWD, T10, T10 + 100, "F1", "x"),
                 tmeta("b", self.CWD, T10 + 3 * H, T10 + 3 * H + 100, "F1", "x")]
        graph = build(transcripts=metas)
        self.assertEqual(len([n for n in graph.to_dict()["nodes"] if n["kind"] == "engineer"]), 2)

    def test_subagents_are_reliable_satellites(self):
        subs = [tr.SubagentMeta("abcdef123456", SESSION_PM1, T10 + 100, T10 + 200)]
        metas = [tmeta(SESSION_PM1, self.CWD, T10 - 100, T10 + 500, entry="cli", subs=subs)]
        graph = build(transcripts=metas)
        n = node(graph, "subagent:%s:abcdef123456" % SESSION_PM1)
        self.assertEqual(n["kind"], "subagent")
        e = edges_of(graph, kind="started", to=n["id"])[0]
        self.assertEqual((e["from"], e["source"], e["confidence"]),
                         ("session:linux:term_aaa1", "transcript", "reliable"))
        self.assertEqual(len(edges_of(graph, kind="reports_to", **{"from": n["id"]})), 1)

    def test_subagent_of_unknown_parent_is_counted_not_drawn(self):
        subs = [tr.SubagentMeta("zzz", "nobody", T10, T10 + 10)]
        graph = build(transcripts=[tmeta("nobody", "/x", T10, T10 + 20, entry="cli", subs=subs)])
        self.assertEqual(graph.meta["subagents_unlinked"], 1)
        self.assertEqual(graph.to_dict()["counts"]["nodes"].get("subagent"), None)

    def test_subagent_of_engineer(self):
        subs = [tr.SubagentMeta("sub1", "done-1", T10 + 2500, T10 + 2600)]
        metas = [tmeta("done-1", self.CWD, T10 + 2400, T10 + 3000, "F1", "x", subs=subs)]
        graph = build(transcripts=metas)
        e = edges_of(graph, kind="started", source="transcript", to="subagent:done-1:sub1")
        self.assertEqual(e[0]["from"], "engineer:F1:%d" % int(T10 + 2400))


class WindowTests(unittest.TestCase):
    CWD = "/home/user/agents/workshop"

    def engineers(self, graph):
        return {n["engineer_id"] for n in graph.to_dict()["nodes"] if n["kind"] == "engineer"}

    def test_24h_window(self):
        metas = [tmeta("a", self.CWD, NOW - 23 * H - 100, NOW - 23 * H, "RECENT", "x"),
                 tmeta("b", self.CWD, NOW - 25 * H - 100, NOW - 25 * H, "OLD", "x")]
        self.assertEqual(self.engineers(build(transcripts=metas)), {"RECENT"})

    def test_window_is_configurable_and_time_is_passed_in(self):
        metas = [tmeta("a", self.CWD, NOW - 3 * H - 100, NOW - 3 * H, "E", "x")]
        self.assertEqual(self.engineers(build(transcripts=metas, window_s=2 * H)), set())
        self.assertEqual(self.engineers(build(transcripts=metas, window_s=4 * H)), {"E"})
        self.assertEqual(self.engineers(build(transcripts=metas, now=NOW + 30 * H)), set())

    def test_running_engineer_always_shown(self):
        table = pi.parse_ps("9 1 Mon Jan 01 00:00:00 2026 claude -p You are engineer OLDRUN. Read briefs/a.md\n",
                            tz=timezone.utc)
        graph = build(live_engineers=pi.find_engineers(table, {}))
        self.assertEqual(self.engineers(graph), {"OLDRUN"})

    def test_old_spawn_dropped(self):
        text = '{"ts":"2026-12-10T10:00:00Z","child_id":"E","brief":"briefs/a.md"}\n'
        graph = build(spawns={"workshop": sp.parse_spawns(text, "workshop")})
        self.assertEqual(self.engineers(graph), set())


class JobTests(unittest.TestCase):
    def test_job_fired_edge_to_named_agent(self):
        job = Job(label="example.morning", kind="launchd", schedule=None, next_expected_at=None, server_id="linux")
        graph = build(jobs=[job], job_targets={"example.morning": "pm"})
        e = edges_of(graph, kind="job_fired")
        self.assertEqual([(x["from"], x["to"], x["source"], x["confidence"]) for x in e],
                         [("job:linux:example.morning", "session:linux:term_aaa1", "launchd", "reliable")])

    def test_job_without_target_has_no_edge(self):
        job = Job(label="example.cleanup", kind="systemd", schedule=None, next_expected_at=None, server_id="linux")
        graph = build(jobs=[job])
        self.assertEqual(edges_of(graph, kind="job_fired"), [])
        self.assertIsNotNone(node(graph, "job:linux:example.cleanup"))


class NoTextTests(unittest.TestCase):
    def test_no_prompt_or_message_text_in_output(self):
        spawn_text = read(os.path.join(GFIX, "spawns_sample.jsonl"))
        metas = [tmeta("s-b9", "/home/user/agents/workshop", T10 + 6, T10 + 900, "B9", "example-graph",
                       subs=[tr.SubagentMeta("sub", "s-b9", T10, T10 + 1)])]
        graph = build(spawns={"workshop": sp.parse_spawns(spawn_text, "workshop")},
                      live_engineers=ps_engineers(), transcripts=metas)
        out = json.dumps(graph.to_dict())
        self.assertNotIn("SECRET-PROMPT-TEXT", out)
        self.assertNotIn("carry them out", out)
        self.assertNotIn("Read CLAUDE.md", out)


class NodeShapeTests(unittest.TestCase):
    def test_attrs_never_replace_id_kind_label(self):
        from console_bridge.graph import Node
        d = Node("job:linux:x", "job", "x", {"kind": "systemd", "id": "bad", "label": "bad", "job_kind": "systemd"}).to_dict()
        self.assertEqual((d["id"], d["kind"], d["label"], d["job_kind"]), ("job:linux:x", "job", "x", "systemd"))


if __name__ == "__main__":
    unittest.main()
