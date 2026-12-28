"""Message-flow events for the Map (FL1): who sent what kind of message to whom, and when.

A flow event never carries message text. Its shape is fixed:

    {"type": "flow", "id": "<stable id>", "at": <epoch>, "from": "<node id>",
     "to": "<node id>", "kind": "<kind>", "source": "<where seen>"}

`from` and `to` are graph node ids (graph.py: `coordinator`, `dept:<id>`, `session:<server>:<terminal>`,
`engineer:<id>:<start>`, `job:<server>:<name>`) plus `owner`, which is NOT a graph node (the
app draws him itself).

Kinds, all seen from data the bridge already reads:
  spawn           a parent starts an engineer           (source "spawns")
  input           Owner sends input/approval to a session (source "audit": control "sent")
  waiting_new     a department/session asks Owner     (source "waiting")
  waiting_answer  Owner answers a waiting item        (source "audit": waiting_answer "answered")
  job_fire        a job fires toward its department     (source "jobs")

`FlowTracker` is fed by the watcher's poll loop (one `observe_*` call per source per tick). The
first call for each source only records a baseline, so a restart never replays the past. It keeps
the last hour, at most 500 events, in memory. The clock is injected. Standard library only.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import threading
import time
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

OWNER = "owner"
KINDS = ("spawn", "input", "waiting_new", "waiting_answer", "job_fire")
RETAIN_S = 3600
MAX_EVENTS = 500
MAX_PER_SECOND = 20            # per stream socket (streaming.py)
_ID_MAX = 200
_FIELDS = ("type", "id", "at", "from", "to", "kind", "source")


def session_node(server_id, terminal_id):
    return "session:%s:%s" % (server_id, terminal_id)


def _short(value):
    return str(value)[:_ID_MAX]


def _iso_epoch(ts):
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _digest(*parts):
    h = hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8", "replace"))
    return h.hexdigest()[:12]


class FlowTracker:
    def __init__(self, clock=time.time, retain_s=RETAIN_S, max_events=MAX_EVENTS,
                 local_server_id="local"):
        self._clock = clock
        self.retain_s = retain_s
        self.max_events = max_events
        self.local_server_id = local_server_id
        self._lock = threading.Lock()
        self._events = collections.deque()      # (seq, event dict)
        self._ids = set()                       # ids of events currently held
        self._seq = 0
        self._seen: Dict[str, set] = {}         # source -> keys seen last pass (None until primed)
        self._primed: set = set()
        self._answering: Dict[str, dict] = {}   # item id -> {"from_dept": ...}

    # ------------------------------------------------------------------ store
    @property
    def seq(self):
        with self._lock:
            return self._seq

    def _prune(self, now):
        cut = now - self.retain_s
        while self._events and (self._events[0][1]["at"] < cut or len(self._events) > self.max_events):
            _, ev = self._events.popleft()
            self._ids.discard(ev["id"])

    def _add(self, now, eid, at, frm, to, kind, source):
        """Add one event (caller holds the lock). Duplicate ids and events older than the
        retention window are ignored."""
        eid = _short(eid)
        at = min(float(at), now)
        if eid in self._ids or at < now - self.retain_s:
            return
        self._seq += 1
        ev = {"type": "flow", "id": eid, "at": at, "from": _short(frm), "to": _short(to),
              "kind": kind, "source": source}
        self._events.append((self._seq, ev))
        self._ids.add(eid)
        self._prune(now)

    def _begin(self, source, keys):
        """Returns True when this pass should emit (the source was primed before)."""
        first = source not in self._primed
        self._primed.add(source)
        old = self._seen.get(source, set())
        self._seen[source] = set(keys)
        return not first, old

    def events(self, since=None, limit=MAX_EVENTS):
        """Events newer than `since` (epoch), oldest first, at most `limit`."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            out = [dict(ev) for _, ev in self._events if since is None or ev["at"] > since]
        return out[-limit:] if len(out) > limit else out

    def since_seq(self, cursor):
        """(events added after sequence number `cursor`, new cursor). For stream sockets."""
        with self._lock:
            out = [dict(ev) for s, ev in self._events if s > cursor]
            return out, self._seq

    # ------------------------------------------------------------------ sources
    def observe_spawns(self, spawn_sets, resolve_parent: Optional[Callable] = None):
        """spawn_sets: {department_id: SpawnSet}. `resolve_parent(record)` returns a graph node id
        for the parent session, or None (then the department node is the sender)."""
        pairs = []
        for dept, sset in (spawn_sets or {}).items():
            for r in getattr(sset, "records", ()):
                pairs.append(("spawn:%s:%s:%d" % (dept, r.child_id, int(r.ts or 0)), dept, r))
        with self._lock:
            emit, old = self._begin("spawns", [p[0] for p in pairs])
            if not emit:
                return
            now = self._clock()
            for key, dept, r in pairs:
                if key in old:
                    continue
                frm = None
                if r.parent == "coordinator":
                    frm = "coordinator"
                elif resolve_parent is not None:
                    try:
                        frm = resolve_parent(r)
                    except Exception:
                        frm = None
                frm = frm or ("dept:" + dept)
                to = "engineer:%s:%d" % (r.child_id, int(r.ts or 0))
                self._add(now, key, r.ts, frm, to, "spawn", "spawns")

    def observe_audit(self, records: Iterable[dict]):
        """Audit records (dicts, oldest first) from the control and waiting-answer lines.
        Only ids, nodes and times are read; no text field is ever copied."""
        keyed: List[Tuple[str, dict]] = []
        counts: Dict[tuple, int] = {}
        for rec in records:
            if not isinstance(rec, dict):
                continue
            ev = rec.get("event")
            res = rec.get("result")
            if ev == "control" and res == "sent":
                base = ("input", rec.get("ts"), rec.get("terminal_id"), rec.get("action"),
                        rec.get("pending_id"))
            elif ev == "waiting" and rec.get("action") == "waiting_answer" and res == "answered":
                base = ("answer", rec.get("ts"), rec.get("item"))
            elif ev == "waiting" and rec.get("action") == "waiting_answer" and res == "answering":
                base = None
            else:
                continue
            if base is None:
                keyed.append(("", rec))
                continue
            n = counts.get(base, 0)
            counts[base] = n + 1
            keyed.append(("%s:%s" % (base[0], _digest(*base, n)), rec))
        with self._lock:
            emit, old = self._begin("audit", [k for k, _ in keyed if k])
            now = self._clock()
            for key, rec in keyed:
                if not key:                      # an "answering" line: remember the department
                    item = rec.get("item")
                    if isinstance(item, str):
                        self._answering[item] = {"from_dept": rec.get("from_dept")}
                        while len(self._answering) > 200:
                            self._answering.pop(next(iter(self._answering)))
                    continue
                if not emit or key in old:
                    continue
                at = _iso_epoch(rec.get("ts")) or now
                if key.startswith("input:"):
                    tid = rec.get("terminal_id")
                    if not isinstance(tid, str) or not tid:
                        continue
                    server = rec.get("server") or self.local_server_id
                    self._add(now, key, at, OWNER, session_node(server, tid), "input", "audit")
                else:
                    info = self._answering.get(rec.get("item")) or {}
                    dept = info.get("from_dept") or rec.get("department_id")
                    if not dept:
                        continue
                    self._add(now, key, at, OWNER, "dept:" + str(dept),
                              "waiting_answer", "audit")

    def observe_waiting(self, items):
        """Open waiting items (readers.waiting.WaitingItem). A new id is a new question."""
        items = list(items or ())
        keys = {"waiting:%s" % i.id: i for i in items}
        with self._lock:
            emit, old = self._begin("waiting", keys)
            if not emit:
                return
            now = self._clock()
            for key, i in keys.items():
                if key in old:
                    continue
                frm = "dept:" + i.from_dept
                if i.session:
                    server, sep, tid = i.session.partition("/")
                    frm = session_node(server, tid) if sep else session_node(self.local_server_id, i.session)
                self._add(now, key, now, frm, OWNER, "waiting_new", "waiting")

    def observe_jobs(self, rows):
        """Job rows (app.JobRow: .job, .fires). A fire not seen before is a `job_fire` toward the
        job's department node; a job with no department has no target and gives no event."""
        found = []
        for r in rows or ():
            job = r.job
            dept = getattr(job, "department_id", None)
            for f in getattr(r, "fires", ()) or ():
                started = getattr(f, "started_at", None)
                if started is None or getattr(f, "skipped", False):
                    continue
                at = started.timestamp()
                found.append(("job_fire:%s:%s:%d" % (job.server_id or "", job.label, int(at)),
                              job, dept, at))
        with self._lock:
            emit, old = self._begin("jobs", [f[0] for f in found])
            if not emit:
                return
            now = self._clock()
            for key, job, dept, at in found:
                if key in old or not dept:
                    continue
                self._add(now, key, at, "job:%s:%s" % (job.server_id or "", job.label),
                          "dept:" + dept, "job_fire", "jobs")


def read_audit_tail(audit_dir, now_dt, max_lines=2000):
    """The last `max_lines` parsed audit lines of this and the previous UTC month, oldest first.
    A missing or unreadable file gives nothing."""
    names = []
    y, m = now_dt.year, now_dt.month
    names.append("%04d-%02d.jsonl" % (y - 1 if m == 1 else y, 12 if m == 1 else m - 1))
    names.append("%04d-%02d.jsonl" % (y, m))
    out = []
    for name in names:
        try:
            with open(os.path.join(audit_dir, name), "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-max_lines:]
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out[-max_lines:]


class RateWindow:
    """At most `limit` sends per one-second window (per stream socket)."""

    def __init__(self, limit=MAX_PER_SECOND):
        self.limit = limit
        self._start = None
        self._n = 0

    def allow(self, now):
        if self._start is None or now - self._start >= 1.0:
            self._start, self._n = now, 0
        if self._n >= self.limit:
            return False
        self._n += 1
        return True
