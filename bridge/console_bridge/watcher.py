"""The watcher: alert rules and push policy (plan section 6, "push rules").

* ``evaluate()`` is pure: snapshot + time in, the list of conditions that should have an open
  alert out. Adding a kind is one entry in ``KINDS`` plus one rule function in ``RULES``.
* ``plan_pushes()`` is pure policy: dedupe, one reminder for urgent kinds, grouping, cap.
* ``Watcher`` ties them to an ``AlertStore`` and a ``Notifier``. ``tick()`` does one pass; no
  thread is started here (the wiring step calls ``tick`` every ``TICK_SECONDS``).

Left to W2: server_down, cron_expiring, the pause flag, the late-job resolution note.
Times are epoch seconds, always passed in.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import state as st
from .alerts import Alert, AlertStore, NORMAL, URGENT, filter_push_text

TICK_SECONDS = 15

WAIT_NORMAL_S = 5 * 60
WAIT_SENSITIVE_S = 60
REMINDER_AFTER_S = 60 * 60
GROUP_WINDOW_S = 2 * 60
SETTLE_S = 30                 # how long a new alert waits so its group can fill up
CAP_COUNT = 6
CAP_WINDOW_S = 10 * 60

# kind -> (default severity, label used in grouped pushes, title)
KINDS: Dict[str, Tuple[str, str, str]] = {
    "question":    (NORMAL, "waiting on you", "Question waiting"),
    "blocked_long": (NORMAL, "blocked", "Approval waiting"),
    "stalled":     (NORMAL, "stalled", "Session stalled"),
    "gone":        (URGENT, "gone", "Session gone"),
    "duplicate":   (URGENT, "duplicate", "Duplicate session"),
    "missed_job":  (URGENT, "missed jobs", "Job missed"),
    "job_failed":  (URGENT, "failed jobs", "Job failed"),
    "usage_floor": (NORMAL, "usage floor", "Usage floor reached"),
    "cron_expiring": (NORMAL, "crons expiring", "Session cron expiring"),
    "server_down": (URGENT, "servers down", "Server down"),
}
CRON_WARN_S = 24 * 3600       # cron_expiring opens this long before a session cron expires
SESSION_KINDS = ("question", "blocked_long", "stalled", "gone", "duplicate")


# ------------------------------------------------------------------ inputs
@dataclass(frozen=True)
class JobCondition:
    """A job's derived status (readers.jobs.job_status) for one server."""
    server_id: str
    label: str
    status: str                       # ok | running | late | missed | failed
    department_id: Optional[str] = None
    started: bool = False             # a start was seen (a late job that has run is not alerted)
    detail: str = ""
    duplicate_runs: int = 0           # readers.jobs.duplicate_runs(); 2 or more raises "duplicate"
    expires_at: Optional[float] = None  # session crons: epoch seconds; opens cron_expiring 24 h before


@dataclass
class Snapshot:
    server_id: str
    sessions: Sequence = ()           # model.Session with .state, .duplicate, .department_id, .stale
    jobs: Sequence[JobCondition] = ()
    usage: Optional[object] = None    # readers.usage.UsageStatus
    sensitive: Iterable[str] = ()       # department ids with sensitive: true
    jobs_known: bool = True           # False: the job source failed; keep job alerts open
    peers: Sequence = ()              # peers.PeerCondition, from PeerMonitor.conditions()


@dataclass(frozen=True)
class Condition:
    server: str
    kind: str
    subject: str
    severity: str
    text: str
    department: Optional[str] = None

    @property
    def key(self):
        return (self.server, self.kind, self.subject)


@dataclass
class Evaluation:
    conditions: List[Condition]
    hold: Set[Tuple[str, str]]        # (server, kind) pairs whose state is unknown: do not resolve


def job_condition(server_id, job, status, fires_started: Optional[bool] = None,
                  duplicate_runs: int = 0, department_id: Optional[str] = None) -> JobCondition:
    """Build a JobCondition from a readers.jobs Job and JobStatus.

    ``department_id`` (from readers.departments.department_for_job) wins over the job's own, so a
    systemd timer that names no department still counts as sensitive."""
    started = fires_started
    if started is None:
        started = bool(status.fire is not None and status.fire.started_at is not None)
    expires = job.expires_at.timestamp() if getattr(job, "expires_at", None) is not None else None
    return JobCondition(server_id, job.label, status.status, department_id or job.department_id,
                        started, status.detail, duplicate_runs, expires)


def session_cron_condition(server_id, cron) -> JobCondition:
    """A JobCondition for a readers.jobs.SessionCron (only its expiry is judged)."""
    return JobCondition(server_id, cron.label, "ok", cron.department, False, "session cron",
                        0, cron.expires_at)


# ------------------------------------------------------------------ rules
def _who(s) -> str:
    return s.department_id or s.name or s.agent or s.terminal_id


def _rule_sessions(snap: Snapshot, now: float, waiting_since: Dict, sensitive: Set[str]) -> Tuple[List[Condition], Set]:
    out: List[Condition] = []
    hold: Set = set()
    seen_waiting = set()
    dup_seen = set()
    for s in snap.sessions:
        if s.server_id != snap.server_id:
            continue
        if getattr(s, "stale", False):
            hold.update((snap.server_id, k) for k in SESSION_KINDS)
            seen_waiting.add(s.key)       # keep its waiting clock
            continue
        is_sensitive = s.department_id in sensitive
        state = s.state
        if state == st.GONE:
            out.append(Condition(snap.server_id, "gone", s.terminal_id, URGENT,
                                 "%s: agent session gone" % _who(s), s.department_id))
        elif state == st.STALLED:
            out.append(Condition(snap.server_id, "stalled", s.terminal_id, NORMAL,
                                 "%s: no output for a long time" % _who(s), s.department_id))
        elif state in (st.WAITING, st.BLOCKED_APPROVAL) and not s.may_be_waiting:
            seen_waiting.add(s.key)
            since = waiting_since.setdefault(s.key, now)
            limit = WAIT_SENSITIVE_S if is_sensitive else WAIT_NORMAL_S
            if now - since >= limit:
                kind = "blocked_long" if state == st.BLOCKED_APPROVAL else "question"
                mins = max(1, int((now - since) // 60))
                what = "needs approval" if kind == "blocked_long" else "is waiting for you"
                out.append(Condition(snap.server_id, kind, s.terminal_id, URGENT if is_sensitive else NORMAL,
                                     "%s %s (%d min)" % (_who(s), what, mins), s.department_id))
        if getattr(s, "duplicate", False) and s.agent_session and s.agent_session not in dup_seen \
                and state != st.GONE:
            dup_seen.add(s.agent_session)
            out.append(Condition(snap.server_id, "duplicate", s.agent_session, URGENT,
                                 "%s: two live sessions share one agent session" % _who(s), s.department_id))
    for k in [k for k in waiting_since if k[0] == snap.server_id and k not in seen_waiting]:
        del waiting_since[k]
    return out, hold


def _rule_jobs(snap: Snapshot, now: float, waiting_since: Dict, sensitive: Set[str]) -> Tuple[List[Condition], Set]:
    out: List[Condition] = []
    for j in snap.jobs:
        if j.server_id != snap.server_id:
            continue
        is_sensitive = j.department_id in sensitive
        if j.status == "failed":
            out.append(Condition(snap.server_id, "job_failed", j.label, URGENT,
                                 "%s failed" % j.label, j.department_id))
        elif j.status == "missed" or (j.status == "late" and is_sensitive):
            # Plan section 6: no start evidence past the grace is "missed". A job that turns up
            # later is "late" (it ran): that resolves this alert with a quiet note (see tick()),
            # except for sensitive jobs, where "late by more than the grace" still alerts.
            what = "did not run on time" if j.status == "missed" else "ran late"
            out.append(Condition(snap.server_id, "missed_job", j.label, URGENT,
                                 "%s %s" % (j.label, what), j.department_id))
        if j.duplicate_runs >= 2:
            out.append(Condition(snap.server_id, "duplicate", "job:" + j.label, URGENT,
                                 "%s ran %d times for one scheduled time" % (j.label, j.duplicate_runs),
                                 j.department_id))
        if j.expires_at is not None and 0 < j.expires_at - now <= CRON_WARN_S:
            hours = max(1, int((j.expires_at - now + 3599) // 3600))
            out.append(Condition(snap.server_id, "cron_expiring", j.label, NORMAL,
                                 "session cron %s expires in about %d h" % (j.label, hours),
                                 j.department_id))
    hold = set() if snap.jobs_known else {(snap.server_id, k) for k in
                                          ("missed_job", "job_failed", "cron_expiring")}
    if not snap.jobs_known:
        hold.add((snap.server_id, "duplicate"))   # a failed job source must not close a job duplicate
    return out, hold


def _rule_peers(snap: Snapshot, now: float, waiting_since: Dict, sensitive: Set[str]) -> Tuple[List[Condition], Set]:
    out: List[Condition] = []
    hold: Set = set()
    for p in snap.peers:
        if p.status == "unknown":
            hold.add((snap.server_id, "server_down"))     # not polled yet: keep what is open
        elif p.alert:
            out.append(Condition(snap.server_id, "server_down", p.peer, URGENT,
                                 p.text or "%s unreachable" % p.peer))
    return out, hold


def _rule_usage(snap: Snapshot, now: float, waiting_since: Dict, sensitive: Set[str]) -> Tuple[List[Condition], Set]:
    u = snap.usage
    if u is None or getattr(u, "state", None) != "ok":
        # No source or a stale reading means unknown, not "cleared": keep what is open.
        return [], {(snap.server_id, "usage_floor")}
    out = []
    reading = u.reading
    for floor in getattr(u, "at_floor", ()):
        pct = reading.weekly_pct if floor == "weekly" else reading.five_hour_pct
        label = "weekly" if floor == "weekly" else "5-hour"
        out.append(Condition(snap.server_id, "usage_floor", floor, NORMAL,
                             "%s usage at %d%%: new work paused" % (label, round(pct or 0))))
    return out, set()


RULES: List[Callable] = [_rule_sessions, _rule_jobs, _rule_usage, _rule_peers]


def evaluate(snap: Snapshot, now: float, waiting_since: Dict) -> Evaluation:
    """Which alerts should be open for this snapshot. ``waiting_since`` is updated in place."""
    sensitive = set(snap.sensitive)
    conditions: List[Condition] = []
    hold: Set = set()
    for rule in RULES:
        c, h = rule(snap, now, waiting_since, sensitive)
        conditions.extend(c)
        hold |= h
    return Evaluation(conditions, hold)


# ------------------------------------------------------------------ push policy
@dataclass
class Push:
    server: str
    title: str
    priority: str           # "urgent" | "default"
    text: str
    keys: List[Tuple[str, str, str]] = field(default_factory=list)
    reminder: bool = False


def _plural(n: int, word: str) -> str:
    return "%d %s" % (n, word)


def _group_text(server: str, alerts: List[Alert]) -> str:
    counts: "OrderedDict[str, int]" = OrderedDict()
    for a in alerts:
        kind = "job_duplicate" if a.kind == "duplicate" and a.subject.startswith("job:") else a.kind
        counts[kind] = counts.get(kind, 0) + 1
    parts = []
    for kind, n in counts.items():
        label = "duplicate runs" if kind == "job_duplicate" else KINDS.get(kind, (NORMAL, kind, kind))[1]
        if kind in SESSION_KINDS:
            parts.append("%d sessions %s" % (n, label) if kind != "question" else "%d sessions waiting on you" % n)
        else:
            parts.append("%d %s" % (n, label))
    depts = {a.department for a in alerts if a.department and a.kind in SESSION_KINDS}
    text = "%s: %s" % (server, ", ".join(parts))
    if len(depts) > 1:
        text += ", %d departments" % len(depts)
    return text


def _cluster_push(server: str, alerts: List[Alert], reminder: bool) -> Push:
    urgent = any(a.severity == URGENT for a in alerts)
    keys = [a.key for a in alerts]
    if len(alerts) == 1:
        a = alerts[0]
        title = KINDS.get(a.kind, (NORMAL, a.kind, a.kind.replace("_", " ").capitalize()))[2]
        line = filter_push_text(a.text)
        text = "%s: %s" % (server, line) if line else server
        if reminder:
            title = "Reminder: " + title
        return Push(server, title, "urgent" if urgent else "default", text, keys, reminder)
    title = ("Reminder: %d alerts" if reminder else "%d alerts") % len(alerts)
    return Push(server, title, "urgent" if urgent else "default",
                filter_push_text(_group_text(server, alerts)) or server, keys, reminder)


def _clusters(alerts: List[Alert]) -> List[List[Alert]]:
    """Alerts opening within GROUP_WINDOW_S of the first one in a cluster go together."""
    out: List[List[Alert]] = []
    for a in sorted(alerts, key=lambda a: (a.opened_at, a.key)):
        if out and a.opened_at - out[-1][0].opened_at <= GROUP_WINDOW_S:
            out[-1].append(a)
        else:
            out.append([a])
    return out


def plan_pushes(open_alerts: List[Alert], now: float, recent_push_count: Callable[[str], int],
                settle_s: float = SETTLE_S) -> List[Push]:
    """Decide what to send now. Pure: does not touch the store.

    New alerts (push_count == 0) wait ``settle_s`` so a burst can group; a group of one goes out
    alone. Urgent alerts get one reminder after 60 minutes unless acknowledged. Per server at
    most CAP_COUNT pushes per CAP_WINDOW_S; if more are due, the surplus becomes one
    "and N more" push (which counts toward the cap). With no room left, alerts simply wait.
    """
    by_server: Dict[str, List[Alert]] = {}
    for a in open_alerts:
        by_server.setdefault(a.server, []).append(a)
    pushes: List[Push] = []
    for server in sorted(by_server):
        alerts = by_server[server]
        new = [a for a in alerts if a.push_count == 0]
        new_clusters = [c for c in _clusters(new) if now - c[0].opened_at >= settle_s]
        remind = [a for a in alerts if a.push_count == 1 and a.severity == URGENT
                  and not a.acknowledged_by and a.last_pushed_at is not None
                  and now - a.last_pushed_at >= REMINDER_AFTER_S]
        due: List[Tuple[List[Alert], bool]] = [(c, False) for c in new_clusters]
        due += [(c, True) for c in _clusters(remind)]
        room = CAP_COUNT - recent_push_count(server)
        if not due or room <= 0:
            continue
        if len(due) <= room:
            chosen = due
            overflow: List[Tuple[List[Alert], bool]] = []
        else:
            chosen = due[:room - 1]
            overflow = due[room - 1:]
        for cluster, reminder in chosen:
            pushes.append(_cluster_push(server, cluster, reminder))
        if overflow:
            n = sum(len(c) for c, _ in overflow)
            urgent = any(a.severity == URGENT for c, _ in overflow for a in c)
            pushes.append(Push(server, "and %d more" % n, "urgent" if urgent else "default",
                               "%s: and %d more alerts, see the app" % (server, n),
                               [a.key for c, _ in overflow for a in c]))
    return pushes


# ------------------------------------------------------------------ the watcher
class Watcher:
    """One server's watcher. Create it, then call ``tick(snapshot, now)`` on a timer."""

    def __init__(self, server_id: str, store: AlertStore, notifier, settle_s: float = SETTLE_S,
                 on_resolved: Optional[Callable] = None, pause_flag=None, usage_history=None):
        # pause_flag: readers.usage.PauseFlag (or None). tick() applies the usage reading to it:
        # set at a floor, cleared when both readings are back under and fresh, untouched if stale.
        self.pause_flag = pause_flag
        self.usage_history = usage_history   # usage_history.UsageHistory (U1) or None
        self.server_id = server_id
        self.store = store
        self.notifier = notifier
        self.settle_s = settle_s
        self.waiting_since: Dict = {}
        # Hook for W2: called as on_resolved(alert, note) after an alert resolves. `note` is a
        # short quiet text (e.g. "ran late") or None. Never pushed. Errors in it are swallowed.
        self.on_resolved = on_resolved

    def tick(self, snapshot: Snapshot, now: float) -> List[Push]:
        """One pass: open/resolve alerts, then send what the push rules allow. Returns what was sent."""
        sent: List[Push] = []
        change = None
        if self.pause_flag is not None:
            try:
                change = self.pause_flag.apply(snapshot.usage, now)
            except OSError:
                pass      # a flag that cannot be written must not stop the alerts
        if self.usage_history is not None:
            try:
                self.usage_history.record(snapshot.usage, now, change)
            except Exception:
                pass      # history is a convenience: it never stops the alerts
        with self.store.batch():
            ev = evaluate(snapshot, now, self.waiting_since)
            want = set()
            for c in ev.conditions:
                self.store.open(c.server, c.kind, c.subject, c.severity, now, c.text, c.department)
                want.add(c.key)
            late_jobs = {j.label for j in snapshot.jobs
                         if j.server_id == self.server_id and j.status == "late"}
            for a in self.store.open_alerts(server=self.server_id):
                if a.kind in KINDS and a.key not in want and (a.server, a.kind) not in ev.hold:
                    note = "ran late" if a.kind == "missed_job" and a.subject in late_jobs else None
                    self.store.resolve(a.key, now, note)  # resolution is never pushed
                    if self.on_resolved is not None:
                        try:
                            self.on_resolved(a, note)
                        except Exception:
                            pass
            self.store.prune(now)
            pushes = plan_pushes(self.store.open_alerts(server=self.server_id), now,
                                 lambda s: self.store.pushes_since(s, now, CAP_WINDOW_S), self.settle_s)
            for p in pushes:
                if self.notifier.send(p.server, p.title, p.priority, p.text, now):
                    self.store.mark_pushed(p.keys, now)
                    self.store.record_push(p.server, now)
                    sent.append(p)
                # on failure nothing is marked: the same push is planned again next tick
        return sent
