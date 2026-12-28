"""The graph builder (plan section 3, "Edge" and "How the bridge builds the graph").

Pure: every input is passed in (sessions from the B2 store, departments from B4,
live engineers from procinfo, transcript metadata, spawn records, jobs) and so is
`now`. The result is a JSON-ready dict for a future `GET /v1/graph`.

Node kinds: coordinator, department, session, engineer, subagent, job, server.
Edge kinds: started, reports_to, job_fired, runs_on, plus two additions to the
plan's list: `can_route_to` (Coordinator to a department, source `fixed`) and
`has_session` (department to one of its panes, source `herdr`).

Who started an engineer, in order of trust:
  1. its spawns.jsonl record, when the parent resolves to a pane (reliable);
  2. the live `ps` chain ending in a pane's foreground process (reliable);
  3. a spawns.jsonl record whose parent is gone: the department (heuristic);
  4. a transcript guess by same cwd and time (heuristic);
  5. the department alone (heuristic).
Nothing from a prompt or a message is ever put in the output.
"""

from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .readers.departments import match_department

WINDOW_S = 24 * 3600
MATCH_SLACK_S = 300.0     # start times of the same engineer from two sources
HEURISTIC_SLACK_S = 10.0
SOURCES = ("herdr", "ps", "transcript", "launchd", "systemd", "spawns", "fixed")


@dataclass
class Node:
    id: str
    kind: str
    label: str
    attrs: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        d = dict(self.attrs)
        d.update({"id": self.id, "kind": self.kind, "label": self.label})   # attrs never replace these
        return d


@dataclass
class Edge:
    from_id: str
    to_id: str
    kind: str
    source: str
    confidence: str
    first_seen: Optional[float]
    last_seen: Optional[float]
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        d = {"from": self.from_id, "to": self.to_id, "kind": self.kind, "source": self.source,
             "confidence": self.confidence, "first_seen": self.first_seen,
             "last_seen": self.last_seen}
        d.update(self.extra)
        return d


@dataclass
class Graph:
    generated_at: float
    window_s: float
    nodes: List[Node]
    edges: List[Edge]
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        nodes = sorted(self.nodes, key=lambda n: n.id)
        edges = sorted(self.edges, key=lambda e: (e.from_id, e.to_id, e.kind, e.source))
        counts: Dict[str, int] = {}
        by_source: Dict[str, int] = {}
        for n in nodes:
            counts[n.kind] = counts.get(n.kind, 0) + 1
        for e in edges:
            k = "%s/%s" % (e.kind, e.source)
            by_source[k] = by_source.get(k, 0) + 1
        return {
            "generated_at": self.generated_at,
            "window_s": self.window_s,
            "nodes": [n.to_dict() for n in nodes],
            "edges": [e.to_dict() for e in edges],
            "counts": {"nodes": counts, "edges": by_source},
            "meta": dict(self.meta),
        }


@dataclass
class _Eng:
    """One engineer, merged from spawns, ps and transcripts."""
    child_id: str
    started: Optional[float]
    pid: Optional[int] = None
    brief: Optional[str] = None
    model: Optional[str] = None
    machine: Optional[str] = None
    dept: Optional[str] = None
    spawn: Any = None
    live: Any = None
    tmeta: Any = None
    node_id: str = ""


def _same_engineer(e, pid, child_id, brief, started):
    close = started is not None and e.started is not None and abs(started - e.started) <= MATCH_SLACK_S
    if pid is not None and e.pid is not None and pid == e.pid and (close or started is None or e.started is None):
        return True
    if child_id != e.child_id:
        return False
    if brief and e.brief and brief != e.brief:
        return False
    return close


class GraphBuilder:
    """Keeps first_seen for edges that have no timestamp of their own."""

    def __init__(self):
        self._first_seen: Dict[tuple, float] = {}

    def _seen(self, key, now):
        return self._first_seen.setdefault(key, now)

    def build(self, *, now, departments=(), sessions=(), workspaces=(), servers=(),
              live_engineers=(), transcripts=(), spawns=None, jobs=(), job_targets=None,
              local_server_id=None, window_s=WINDOW_S, agents_root=None):
        departments = list(departments)
        job_targets = job_targets or {}
        spawns = spawns or {}
        nodes: Dict[str, Node] = {}
        edges: List[Edge] = []
        cutoff = now - window_s

        def add_node(node):
            nodes.setdefault(node.id, node)
            return nodes[node.id]

        def add_edge(frm, to, kind, source, conf, first=None, last=None, **extra):
            key = (frm, to, kind, source)
            if first is None:
                first = self._seen(key, now)
            edges.append(Edge(frm, to, kind, source, conf, first, now if last is None else last, extra))

        # ---- fixed and herdr-derived nodes ------------------------------------
        add_node(Node("coordinator", "coordinator", "Coordinator", {"source": "fixed"}))
        for d in departments:
            add_node(Node("dept:" + d.id, "department", d.name,
                          {"department_id": d.id, "server_id": d.server_id, "folder": d.folder}))
            add_edge("coordinator", "dept:" + d.id, "can_route_to", "fixed", "reliable")
        for s in servers:
            add_node(Node("server:" + s.id, "server", s.name or s.id,
                          {"server_id": s.id, "reachable": bool(getattr(s, "reachable", False))}))

        labels = {(w.server_id, w.workspace_id): w.label for w in workspaces}
        session_node: Dict[tuple, str] = {}
        by_agent_session: Dict[str, str] = {}
        by_pane: Dict[tuple, str] = {}
        by_name: Dict[str, str] = {}
        session_dept: Dict[str, Optional[str]] = {}
        session_server: Dict[str, str] = {}
        coordinator_dir = os.path.join(os.path.expanduser(agents_root), "coordinator") if agents_root else None
        coordinator_by_dept: List[tuple] = []     # rule (a): (node id, session) with department_id coordinator
        coordinator_by_cwd: List[tuple] = []      # rule (b): (node id, session) with cwd under <agents_root>/coordinator
        for s in sessions:
            if getattr(s, "exited", False) or getattr(s, "gone_at", None) is not None:
                continue
            label = labels.get((s.server_id, s.workspace_id), "")
            dept = match_department(departments, label or None, s.cwd)
            if not s.agent and dept is None:
                continue
            nid = "session:%s:%s" % (s.server_id, s.terminal_id)
            session_node[(s.server_id, s.terminal_id)] = nid
            session_dept[nid] = dept
            session_server[nid] = s.server_id
            add_node(Node(nid, "session", label or s.name or s.terminal_title or s.terminal_id, {
                "server_id": s.server_id, "terminal_id": s.terminal_id, "pane_id": s.pane_id,
                "workspace_label": label, "agent": s.agent, "name": s.name, "cwd": s.cwd,
                "department_id": dept, "state": s.state or s.herdr_status}))
            if dept == "coordinator":
                coordinator_by_dept.append((nid, s))
            if coordinator_dir and _under(s.cwd, coordinator_dir):
                coordinator_by_cwd.append((nid, s))
            if s.agent_session:
                by_agent_session[s.agent_session] = nid
            if s.pane_id:
                by_pane[(s.server_id, s.pane_id)] = nid
            if s.name:
                by_name.setdefault(s.name, nid)
            if dept:
                add_edge("dept:" + dept, nid, "has_session", "herdr", "reliable")
            if "server:" + s.server_id not in nodes:
                add_node(Node("server:" + s.server_id, "server", s.server_id,
                              {"server_id": s.server_id, "reachable": True}))
            add_edge(nid, "server:" + s.server_id, "runs_on", "herdr", "reliable")

        # ---- Coordinator's state: the coordinator node takes its session's fields ------------
        coordinator_rule, coordinator_nid, coordinator_sess = _pick_coordinator(coordinator_by_dept, coordinator_by_cwd)
        coordinator_attrs = nodes["coordinator"].attrs
        if coordinator_sess is None:
            coordinator_attrs.update({"state": None, "server_id": None, "terminal_id": None,
                               "pane_id": None, "session_id": None})
        else:
            coordinator_attrs.update({"state": coordinator_sess.state or coordinator_sess.herdr_status,
                               "server_id": coordinator_sess.server_id, "terminal_id": coordinator_sess.terminal_id,
                               "pane_id": coordinator_sess.pane_id, "session_id": coordinator_nid})
            add_edge("coordinator", coordinator_nid, "has_session", "herdr", "reliable")

        # ---- engineers: merge spawns, ps, transcripts -------------------------
        engs: List[_Eng] = []
        malformed = orphans = 0
        for dept_id, sset in spawns.items():
            malformed += sset.malformed
            orphans += sset.orphan_exits
            for r in sset.records:
                engs.append(_Eng(child_id=r.child_id, started=r.ts, pid=r.pid, brief=_brief(r.brief),
                                 model=r.model, machine=r.machine, dept=r.department_id or dept_id,
                                 spawn=r))
        for le in live_engineers:
            cid = le.engineer_id or "pid%d" % le.pid
            hit = _find(engs, le.pid, cid, le.brief, le.started)
            if hit is None:
                hit = _Eng(child_id=cid, started=le.started, pid=le.pid, brief=le.brief, model=le.model)
                engs.append(hit)
            hit.live = le
            hit.pid = hit.pid or le.pid
            hit.brief = hit.brief or le.brief
            hit.model = hit.model or le.model
        pm_metas = []
        for t in transcripts:
            if not t.is_print:
                pm_metas.append(t)
                continue
            cid = t.engineer_id or t.session_id[:8]
            hit = _find(engs, None, cid, t.brief, t.first_ts)
            if hit is None:
                hit = _Eng(child_id=cid, started=t.first_ts, brief=t.brief)
                engs.append(hit)
            hit.tmeta = t
            hit.brief = hit.brief or t.brief
            if hit.dept is None:
                hit.dept = match_department(departments, None, t.cwd)

        eng_nodes: Dict[int, str] = {}
        shown: List[_Eng] = []
        for e in engs:
            ended = _ended(e)
            if e.live is None and (ended if ended is not None else (e.started or 0)) < cutoff:
                continue
            e.node_id = "engineer:%s:%d" % (e.child_id, int(e.started or 0))
            shown.append(e)
            if e.pid is not None:
                eng_nodes[e.pid] = e.node_id
        for e in shown:
            ended = _ended(e)
            if e.live is not None:
                state = "running"
            elif e.spawn is not None and e.spawn.exited:
                state = "finished"
            elif e.tmeta is not None:
                state = "finished"
            else:
                state = "unknown"
            attrs = {"engineer_id": e.child_id, "brief": e.brief, "model": e.model,
                     "pid": e.pid if e.live is not None else None, "state": state,
                     "started": e.started, "ended": None if state == "running" else ended,
                     "exit_code": e.spawn.exit_code if e.spawn is not None else None,
                     "session_id": e.tmeta.session_id if e.tmeta is not None else None,
                     "report": e.spawn.report if e.spawn is not None else None,
                     "department_id": e.dept}
            add_node(Node(e.node_id, "engineer", e.child_id, attrs))
            first = e.started
            last = now if state == "running" else (ended if ended is not None else e.started)
            parent_id, source, conf, extra = self._parent(
                e, departments, session_node, by_agent_session, by_pane, eng_nodes, pm_metas,
                session_dept)
            if parent_id is not None:
                add_edge(parent_id, e.node_id, "started", source, conf, first, last, **extra)
                add_edge(e.node_id, parent_id, "reports_to", source, conf, first, last, **extra)
                if e.dept is None and parent_id.startswith("session:"):
                    nodes[e.node_id].attrs["department_id"] = session_dept.get(parent_id)
            # where it ran
            server_id = (e.spawn.machine if e.spawn is not None and e.spawn.machine else None)
            if server_id is None and parent_id in session_server:
                server_id = session_server[parent_id]
            server_id = server_id or local_server_id
            if server_id:
                if "server:" + server_id not in nodes:
                    add_node(Node("server:" + server_id, "server", server_id,
                                  {"server_id": server_id, "reachable": None}))
                src = "ps" if e.live is not None else ("spawns" if e.spawn is not None else "transcript")
                add_edge(e.node_id, "server:" + server_id, "runs_on", src,
                         "heuristic" if src == "transcript" else "reliable", first, last)

        # ---- jobs --------------------------------------------------------------
        job_ids: Dict[str, str] = {}
        for j in jobs:
            jid = "job:%s:%s" % (j.server_id or "", j.label)
            job_ids[j.label] = jid
            add_node(Node(jid, "job", j.label, {"job_kind": j.kind, "server_id": j.server_id,
                                                "department_id": j.department_id}))
            target = job_targets.get(j.label)
            tnode = by_name.get(target) if target else None
            if tnode:
                src = j.kind if j.kind in ("launchd", "systemd") else "fixed"
                add_edge(jid, tnode, "job_fired", src, "reliable")
        for e in shown:
            if e.spawn is not None and e.spawn.job:
                jid = job_ids.get(e.spawn.job)
                if jid is None:
                    jid = "job::" + e.spawn.job
                    add_node(Node(jid, "job", e.spawn.job, {"job_kind": None, "server_id": None,
                                                           "department_id": e.dept}))
                add_edge(jid, e.node_id, "job_fired", "spawns", "reliable", e.started, e.started)

        # ---- in-process sub-agents --------------------------------------------
        unlinked = 0
        eng_by_session = {e.tmeta.session_id: e.node_id for e in shown if e.tmeta is not None}
        for t in transcripts:
            parent = by_agent_session.get(t.session_id) or eng_by_session.get(t.session_id)
            for sub in t.subagents:
                ref = sub.last_ts if sub.last_ts is not None else sub.first_ts
                if ref is not None and ref < cutoff:
                    continue
                if parent is None:
                    unlinked += 1
                    continue
                sid = "subagent:%s:%s" % (t.session_id, sub.agent_id)
                add_node(Node(sid, "subagent", sub.agent_id[:8],
                              {"agent_id": sub.agent_id, "parent_session_id": t.session_id,
                               "started": sub.first_ts, "ended": sub.last_ts}))
                add_edge(parent, sid, "started", "transcript", "reliable", sub.first_ts, sub.last_ts)
                add_edge(sid, parent, "reports_to", "transcript", "reliable", sub.first_ts, sub.last_ts)

        meta = {"spawn_lines_malformed": malformed, "spawn_exits_without_start": orphans,
                "subagents_unlinked": unlinked, "coordinator_session_rule": coordinator_rule}
        return Graph(generated_at=now, window_s=window_s, nodes=list(nodes.values()),
                     edges=edges, meta=meta)

    # ---- parent resolution --------------------------------------------------------
    def _parent(self, e, departments, session_node, by_agent_session, by_pane, eng_nodes,
                pm_metas, session_dept):
        dept_node = "dept:" + e.dept if e.dept else None
        spawn_unresolved = False
        if e.spawn is not None and (e.spawn.parent or e.spawn.parent_session):
            r = e.spawn
            nid = by_agent_session.get(r.parent_session) if r.parent_session else None
            if nid is None and r.parent:
                if r.parent == "coordinator":
                    return "coordinator", "spawns", "reliable", {}
                nid = (by_pane.get((r.machine, r.parent)) if r.machine else None) \
                    or next((v for (sv, pid_), v in by_pane.items() if pid_ == r.parent), None) \
                    or next((v for (sv, tid), v in session_node.items() if tid == r.parent), None)
            if nid is not None:
                return nid, "spawns", "reliable", {}
            spawn_unresolved = True
        if e.live is not None:
            le = e.live
            if le.parent_engineer_pid in eng_nodes:
                return eng_nodes[le.parent_engineer_pid], "ps", "reliable", {}
            if le.terminal_id:
                nid = next((v for (sv, tid), v in session_node.items() if tid == le.terminal_id), None)
                if nid is not None:
                    return nid, "ps", "reliable", {}
        if spawn_unresolved:
            return dept_node, "spawns", "heuristic", {}
        if e.tmeta is not None and e.tmeta.cwd and e.started is not None:
            cands = [m for m in pm_metas
                     if m.cwd == e.tmeta.cwd and m.first_ts is not None and m.last_ts is not None
                     and m.first_ts <= e.started + HEURISTIC_SLACK_S
                     and m.last_ts >= e.started - HEURISTIC_SLACK_S]
            if cands:
                best = max(cands, key=lambda m: m.first_ts)
                nid = by_agent_session.get(best.session_id)
                return (nid or dept_node), "transcript", "heuristic", {"candidates": len(cands)}
        if dept_node is not None:
            src = "spawns" if e.spawn is not None else ("transcript" if e.tmeta is not None else "ps")
            return dept_node, src, "heuristic", {}
        return None, None, None, {}


def _brief(path):
    """spawns.jsonl briefs look like `briefs/<name>.md`; the graph keeps `<name>`."""
    if not path:
        return None
    name = path.rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name


def _under(cwd, folder):
    """True when `cwd` is `folder` or a path below it (whole components only)."""
    if not cwd or not folder:
        return False
    c, f = posixpath.normpath(str(cwd)), posixpath.normpath(folder)
    return c == f or c.startswith(f.rstrip("/") + "/")


def _pick_coordinator(by_dept, by_cwd):
    """Coordinator's session by the first rule that matches: (a) department `coordinator`, then (b) cwd under
    `<agents_root>/coordinator`. Within a rule the latest `last_output_at` wins; ties go to the lowest
    node id. Returns (rule, node id, session) or (None, None, None)."""
    for rule, cands in (("a", by_dept), ("b", by_cwd)):
        if cands:
            nid, s = min(cands, key=lambda c: (c[1].last_output_at is None,
                                               -(c[1].last_output_at or 0.0), c[0]))
            return rule, nid, s
    return None, None, None


def _find(engs, pid, child_id, brief, started):
    for e in engs:
        if _same_engineer(e, pid, child_id, brief, started):
            return e
    return None


def _ended(e):
    if e.live is not None:
        return None
    if e.spawn is not None and e.spawn.exit_ts is not None:
        return e.spawn.exit_ts
    if e.tmeta is not None and e.tmeta.last_ts is not None:
        return e.tmeta.last_ts
    return None


def build_graph(**kwargs):
    """One-shot helper: `GraphBuilder().build(**kwargs)`."""
    return GraphBuilder().build(**kwargs)
