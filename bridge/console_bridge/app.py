"""App assembly (AP1): builds every part of the bridge from the config and runs it.

`Runtime` owns the parts, one per concern, each written by a different engineer:

  herdr client + feed thread + StateStore   (B2)     department matcher            (B4)
  graph builder, ps chain, transcripts      (B2b)    kanban reader                 (K1)
  watcher thread (every 15 s) + alert store (W1)     journal (23:55 + on demand)   (J1)
  stream hub + shared read-only observers   (B3)     HTTP server, gate, audit      (B1)

Routes live in `api.py` and read only through the `Runtime` methods below.

AP2 wiring (waves 4 and 5):
  * **read-only switch** (`read_only` in bridge.json, default true). Read-only: no write route
    is registered at all (input, approve, confirm, pending, lifecycle, waiting answer, alert ack;
    they answer 404 like any unknown path), no `Controller` (so no input client) is built, and
    `/v1/state` says `"read_only": true`. Read-write: C1's control routes, C3's lifecycle routes,
    C4's waiting answer and the alert ack are registered.
  * W2: job -> department map and duplicate runs, session crons (state_dir/session-crons.json),
    the usage pause flag (written by the watcher, shown by /v1/usage and `paused_banner`), and
    peer health polled by its own small thread (`console-peers`), off the watcher's path.
  * X1: the transcript search index, updated by its own thread every 45 s (`console-search`),
    and the search / transcript routes (api.py). A1's audit routes (reads) are always on.

Threads: the herdr feed, the watcher, the journal scheduler, peers (only with peer URLs) and
search. `stop()` ends all of them, closes stream sockets and stops every observer process.
Nothing starts at construction. Standard library only.
"""
from __future__ import annotations

import dataclasses
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from . import alerts as alerts_mod
from . import flow as flow_mod, journal, notify, peers as peers_mod, procinfo, spawns, state as state_mod, streaming, watcher
from .graph import GraphBuilder
from .herdr_client import HerdrClient, HerdrError, HerdrFeed, StateStore
from .readers import departments as dept_mod
from .readers import jobs as jobs_mod
from . import usage_history as usage_history_mod
from .readers import kanban, launchd, systemd, usage as usage_mod, waiting
from .server import BridgeApp

JOBS_CACHE_S = 30.0
LIVE_CACHE_S = 10.0
KANBAN_CACHE_S = 15.0
WAITING_CACHE_S = 5.0
GRAPH_WINDOW_S = 24 * 3600
SEARCH_TICK_S = 45.0                # transcript index update (cheap when nothing changed)
PEER_TICK_S = 60.0                  # peer /health poll; the 5-minute rule needs about this
CRONS_CACHE_S = 30.0
JOURNAL_AT = (23, 55)               # local time, in `tz`
JOURNAL_CACHE_S = 60.0             # GET of today's page: rebuilt at most once a minute (SR1 F6)
FIRE_LOOKBACK = timedelta(days=21)


@dataclasses.dataclass
class JobRow:
    job: jobs_mod.Job
    status: jobs_mod.JobStatus
    fires: list
    fire_statuses: list
    problems: list
    duplicates: int = 0


# ---------------------------------------------------------------- default job source (systemd)
def systemd_jobs(tz_name):
    """Jobs from `systemctl --user` (read-only). Returns (jobs, problem or None)."""
    try:
        infos = systemd.parse_list_timers(systemd.run_list_timers())
    except (systemd.SystemdError, OSError, subprocess.SubprocessError) as e:
        return [], "systemd timers unreadable: %s" % str(e)[:120]
    out = []
    for info in infos:
        schedule = evidence = None
        try:
            schedule = systemd.parse_timer_calendars(
                systemd.run_show(info.unit, ["TimersCalendar"]), tz_name)
        except (systemd.SystemdError, OSError, subprocess.SubprocessError, ValueError):
            pass
        if info.activates:
            try:
                evidence = systemd.parse_service_evidence(
                    systemd.run_show(info.activates, ["ActiveState", "Result", "ExecMainStatus",
                                                      "ExecMainStartTimestamp",
                                                      "ExecMainExitTimestamp"]), tz_name)
            except (systemd.SystemdError, OSError, subprocess.SubprocessError, ValueError):
                pass
        out.append(systemd.timer_to_job(info, schedule, evidence))
    return out, None


LAUNCHD_MAX_FILES = 200
LAUNCHD_MAX_PLIST = 256 * 1024


def _mask_command(job):
    """Mask secret-looking ProgramArguments (the command is not in any API output today)."""
    from .secret_filter import looks_secret
    if not job.command:
        return job
    return dataclasses.replace(job, command=tuple(
        "[hidden]" if looks_secret(a) else a for a in job.command))


def launchd_label_listed(label, prefixes, dept_map):
    """D3 filter. A label named in departments.json is always listed. With `prefixes` set, only
    labels starting with one are listed. With none set: only department labels if any department
    names a job, otherwise everything."""
    if dept_map and dept_mod.department_for_job(dept_map, label):
        return True
    if prefixes:
        return any(label.startswith(p) for p in prefixes)
    return not dept_map


def launchd_jobs(*args, **kwargs):
    """See _launchd_jobs. One poll at a time: the runs state file is read, changed and rewritten."""
    with launchd.runs_lock:
        return _launchd_jobs(*args, **kwargs)


def _launchd_jobs(tz_name, agents_dir, uid=None, runner=None, state_path=None, now_fn=None,
                  label_prefixes=(), dept_map=None, poll_slack=timedelta(seconds=JOBS_CACHE_S)):
    """Jobs from the plists in `agents_dir`, with evidence from read-only `launchctl print`.
    Returns (jobs, problem or None). `runner(uid, label)` returns print text or None (not loaded).
    `state_path` (LJ2, D2): the launchd-runs.json file; a `runs` increase becomes an observation.
    `label_prefixes` / `dept_map` (LJ2, D3): see launchd_label_listed. `now_fn()` is the clock."""
    uid = os.getuid() if uid is None else uid
    runner = runner or launchd.run_launchctl_print
    try:
        names = sorted(os.listdir(agents_dir))
    except OSError:
        return [], "launchd agents folder unreadable"
    notes, files, skipped = [], [], 0
    for name in names:
        if name.startswith(".") or not name.endswith(".plist"):
            continue
        path = os.path.join(agents_dir, name)
        try:
            st = os.lstat(path)
        except OSError:
            skipped += 1
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > LAUNCHD_MAX_PLIST:
            skipped += 1
            continue
        files.append(path)
    if len(files) > LAUNCHD_MAX_FILES:
        notes.append("%d plist files beyond the first %d not read" % (len(files) - LAUNCHD_MAX_FILES,
                                                                     LAUNCHD_MAX_FILES))
        files = files[:LAUNCHD_MAX_FILES]
    if skipped:
        notes.append("%d plist file(s) skipped (symlink, not a regular file, or over 256 KiB)" % skipped)
    now = now_fn().astimezone(ZoneInfo(tz_name)) if now_fn else datetime.now(ZoneInfo(tz_name))
    out, bad, filtered = [], 0, 0
    state, state_note, runs_seen = {}, None, set()
    if state_path:
        state, state_note = launchd.load_runs_state(state_path)
        if state_note:
            notes.append(state_note)
    for path in files:
        try:
            with open(path, "rb") as f:
                data = f.read(LAUNCHD_MAX_PLIST + 1)
            if len(data) > LAUNCHD_MAX_PLIST:
                raise launchd.LaunchdError("too large")
            job = launchd.parse_plist(data, now, tz_name)
            if not launchd.LABEL_RE.match(job.label):
                raise launchd.LaunchdError("bad label")
        except (launchd.LaunchdError, OSError, ValueError):
            bad += 1
            continue
        if not launchd_label_listed(job.label, tuple(label_prefixes), dept_map):
            filtered += 1
            continue
        evidence = None
        try:
            text = runner(uid, job.label)
            if text is not None:
                evidence = launchd.parse_launchctl_print(text)
        except (launchd.LaunchdError, OSError, subprocess.SubprocessError, ValueError):
            pass
        if state_path:
            launchd.apply_runs(state, job.label, evidence, now)
            evidence = launchd.evidence_with_observations(evidence, state, job.label, poll_slack)
            runs_seen.add(job.label)
        out.append(launchd.with_evidence(_mask_command(job), evidence))
    if state_path:
        try:
            # forget labels that are no longer listed, then save (atomic, 0600)
            for label in [k for k in state if k not in runs_seen]:
                del state[label]
            launchd.save_runs_state(state_path, state)
        except OSError:
            notes.append("launchd runs state file not writable")
    if filtered:
        notes.append("%d plist(s) not listed (outside launchd_label_prefixes / department jobs)" % filtered)
    if bad:
        notes.append("%d plist file(s) unreadable or invalid" % bad)
    return out, ("launchd: " + "; ".join(notes)) if notes else None


def default_load_probe():
    """A light `pgrep`: "Godot running" or None (the Linux server normally has none)."""
    try:
        r = subprocess.run(["pgrep", "-x", "Godot"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    return "Godot running" if r.returncode == 0 and r.stdout.strip() else None


# ---------------------------------------------------------------- the runtime
class Runtime:
    def __init__(self, config, *, whois=None, client=None, notifier=None, clock=time.time,
                 jobs_source=None, ps_runner=None, load_probe=None, tz=journal.DEFAULT_TZ,
                 tick_s=watcher.TICK_SECONDS, feed_options=None, herdr_cmd=None,
                 observer_options=None, journal_dir=None, journal_at=JOURNAL_AT,
                 watcher_settle_s=watcher.SETTLE_S, stream=True, control_push_async=True,
                 peer_check=None, peer_tick_s=PEER_TICK_S, search_tick_s=SEARCH_TICK_S,
                 search_dir=None, search_rate_limit=None, lifecycle_runner=None,
                 lifecycle_home=None, lifecycle_push_async=None):
        self.config = config
        self.clock = clock
        self.tz = tz
        self.tick_s = tick_s
        self.peer_tick_s = peer_tick_s
        self.search_tick_s = search_tick_s
        self.journal_at = journal_at
        self.read_only = bool(getattr(config, "read_only", True))
        self.app = BridgeApp(config, whois=whois)
        self._ps_runner = ps_runner
        if jobs_source is None:
            if getattr(config, "jobs_source", "systemd") == "launchd":
                agents_dir = config.launchd_agents_dir
                jobs_source = lambda: self._launchd_source(agents_dir)  # noqa: E731
            else:
                jobs_source = lambda: systemd_jobs(self.tz)  # noqa: E731
        self._jobs_source = jobs_source
        self._load_probe = load_probe or default_load_probe
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._started = False
        self._cache: Dict[str, tuple] = {}
        self._cache_lock = threading.Lock()
        self._journal_lock = threading.Lock()
        self._last_seen: Dict[str, float] = {}
        self._seen_lock = threading.Lock()
        self._seeded_seen = False

        self.state_dir = config.state_dir
        self.jobs_dir = os.path.join(self.state_dir, "jobs")
        self.usage_path = os.path.join(self.state_dir, "usage.json")
        self.pause_flag_path = os.path.join(self.state_dir, "usage-pause")
        self.usage_history_path = os.path.join(self.state_dir, "usage-history.jsonl")
        self.usage_events_path = os.path.join(self.state_dir, "usage-events.jsonl")
        self.session_crons_path = os.path.join(self.state_dir, "session-crons.json")
        self.alerts_path = os.path.join(self.state_dir, "alerts.json")
        self.journal_dir = journal_dir or os.path.join(self.state_dir, "journal")
        self.waiting_dir = os.path.join(config.agents_root, "waiting")

        # departments (reloaded when the file changes)
        self._dept_key = None
        self._dept_loaded = False
        self._dept_lock = threading.Lock()
        self._departments: List[dept_mod.Department] = []
        self.departments_problem: Optional[str] = None

        # herdr
        self.client = client or HerdrClient(config.herdr_socket)
        self.store = StateStore(config.server_id, clock=clock)
        self.feed = HerdrFeed(self.client, self.store, **(feed_options or {}))

        # alerts and the watcher
        self.alert_store = alerts_mod.AlertStore(self.alerts_path)
        if notifier is None:
            notifier = notify.make_notifier(notify.load_notify_config(config.notify_path))
        self.notifier = notifier
        self.pause = usage_mod.PauseFlag(self.pause_flag_path)
        self.usage_history = usage_history_mod.UsageHistory(self.usage_history_path, self.usage_events_path)
        self.watcher = watcher.Watcher(config.server_id, self.alert_store, notifier,
                                       settle_s=watcher_settle_s, pause_flag=self.pause,
                                       usage_history=self.usage_history)

        # peers (W2): polled by their own thread, read by the watcher
        self._peer_check = peer_check or peers_mod.http_health_check
        self._peer_lock = threading.Lock()
        self.peer_monitor = peers_mod.PeerMonitor(
            dict(getattr(config, "peer_health_urls", ()) or ()), self._peer_check,
            mac_sleep_is_normal=bool(getattr(config, "mac_sleep_is_normal", False)))

        # transcript search (X1): its own thread updates the index
        from .search import SearchIndex
        self.search = SearchIndex(
            config.transcripts_root, search_dir or os.path.join(self.state_dir, "search"),
            departments=self.departments,
            retention_days=getattr(config, "search_retention_days", 90), now=clock,
            audit_log=self.app.audit, server=config.server_id,
            **({"rate_limit": search_rate_limit} if search_rate_limit else {}))
        self.search_last = None             # counts from the last update, or None
        self.search_problem = None

        # graph and transcripts
        from .transcripts import TranscriptIndex
        self.graph_builder = GraphBuilder()
        self.transcripts = TranscriptIndex(config.transcripts_root)

        # message flow (FL1): fed by the watcher tick, read by the stream and /v1/flow
        self.flow = flow_mod.FlowTracker(clock=clock, local_server_id=config.server_id)

        # streaming
        self.observers = None
        self.hub = None
        if stream:
            self.observers = streaming.ObserverManager(
                herdr_cmd or [config.herdr_bin], self.store, self.client,
                **(observer_options or {}))
            self.hub = streaming.StreamHub(self.app, self.store, self.observers,
                                           derive=self.derive_sessions, flow=self.flow)
            streaming.install(self.app, self.hub)

        from . import api, routes_audit
        api.install(self)                       # reads; plus the alert ack when read-write
        routes_audit.register_routes(self.app.router, self)     # reads (an export logs a line)

        from . import control
        self.controller = None
        self.lifecycle = None
        self.waiting_answerer = None
        self._static_last_sent = {}
        if self.read_only:
            # No Controller: no input client exists. Last-sent lines still show, from the audit.
            self._static_last_sent = control.seed_last_sent(config.audit_dir)
        else:
            # control (C1): the only path that sends input to herdr
            self.controller = control.Controller(
                config.server_id, self.app.audit, self.client, self.departments, notifier,
                herdr_socket=config.herdr_socket, clock=clock, audit_dir=config.audit_dir,
                push_async=control_push_async)
            control.install(self, self.controller)
            from . import routes_lifecycle, routes_waiting
            self.lifecycle = routes_lifecycle.register_routes(
                self.app.router, self, runner=lifecycle_runner, home=lifecycle_home,
                push_async=control_push_async if lifecycle_push_async is None else lifecycle_push_async)
            self.waiting_answerer = routes_waiting.register_routes(self.app.router, self)

    # ------------------------------------------------------------ time
    def now(self):
        return self.clock()

    def now_dt(self, now=None):
        return datetime.fromtimestamp(self.now() if now is None else now, timezone.utc)

    # ------------------------------------------------------------ small cache
    def cached(self, name, ttl, fn):
        t = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(name)
            if hit is not None and t - hit[0] < ttl:
                return hit[1]
        value = fn()
        with self._cache_lock:
            self._cache[name] = (time.monotonic(), value)
        return value

    def invalidate(self, name):
        """Drop one cached value (e.g. "waiting" after an answer is written)."""
        with self._cache_lock:
            self._cache.pop(name, None)

    # ------------------------------------------------------------ departments
    def departments(self):
        """The current departments (reloaded when the file changes). Thread-safe: the HTTP
        handlers, the watcher and the search thread all call it."""
        path = self.config.departments_path
        with self._dept_lock:
            try:
                st = os.stat(path)
                key = (st.st_mtime_ns, st.st_size)
            except OSError:
                key = None
            if key != self._dept_key or not self._dept_loaded:
                self._dept_loaded = True
                self._dept_key = key
                try:
                    self._departments = list(dept_mod.load_departments(path))
                    self.departments_problem = None
                except dept_mod.DepartmentError as e:
                    self._departments = []
                    self.departments_problem = "departments: %s" % str(e)[:160]
            return list(self._departments)

    def department_of(self, session, labels, depts=None):
        depts = self.departments() if depts is None else depts
        return dept_mod.match_department(depts, labels.get(session.workspace_id) or None, session.cwd)

    # ------------------------------------------------------------ waiting items
    def waiting_items(self):
        def load():
            items, problems = waiting.read_waiting(self.waiting_dir)
            return [i for i in items if i.status == "open"], problems
        return self.cached("waiting", WAITING_CACHE_S, load)

    # ------------------------------------------------------------ sessions with derived state
    def derive_sessions(self, now=None):
        """Sessions with state, flags and department_id; workspaces get theirs too."""
        now = self.now() if now is None else now
        depts = self.departments()
        by_id = {d.id: d for d in depts}
        workspaces = self.store.workspaces()
        labels = {w.workspace_id: w.label for w in workspaces}
        for w in workspaces:
            w.department_id = dept_mod.match_department(depts, w.label or None, None)
        items, _ = self.waiting_items()
        named = set()
        for i in items:
            if i.session:
                named.add(i.session)

        def dept_id(s):
            return self.department_of(s, labels, depts)

        def stall(s):
            d = by_id.get(dept_id(s))
            if d is not None and d.stall_minutes:
                return float(d.stall_minutes) * 60.0
            return state_mod.DEFAULT_STALL_LIMIT_S

        def has_item(s):
            return s.terminal_id in named or ("%s/%s" % (s.server_id, s.terminal_id)) in named

        sessions = self.store.derive_all(now, stall_limit_s=stall, open_waiting_item=has_item)
        controller = getattr(self, "controller", None)
        static_sent = getattr(self, "_static_last_sent", {})
        paused = self.pause_flag()
        for s in sessions:
            s.department_id = dept_id(s)
            sent = controller.last_sent(s.terminal_id) if controller is not None \
                else static_sent.get(s.terminal_id)
            if sent:
                s.last_sent, s.last_sent_at = sent["text"], sent["at"]
            s.paused_banner = bool(paused and s.agent and not s.exited)
        return sessions

    # ------------------------------------------------------------ usage
    def usage(self, now=None):
        return usage_mod.read_usage(self.usage_path, self.now() if now is None else now)

    def usage_history_body(self, hours, now=None):
        return self.usage_history.read(self.now() if now is None else now, hours)

    def pause_flag(self):
        return usage_mod.is_paused(self.pause_flag_path)

    def pause_info(self):
        """The pause flag's contents ({reason, reading_time, floors, set_at}) or None."""
        return usage_mod.read_pause(self.pause_flag_path)

    # ------------------------------------------------------------ jobs
    def _launchd_source(self, agents_dir):
        try:
            dmap = dept_mod.job_department_map(self.departments())
        except Exception:
            dmap = {}
        return launchd_jobs(self.tz, agents_dir,
                            state_path=os.path.join(self.state_dir, launchd.RUNS_STATE_NAME),
                            now_fn=lambda: self.now_dt(),
                            label_prefixes=self.config.launchd_label_prefixes, dept_map=dmap)

    def _job_defs(self):
        def load():
            try:
                jobs, problem = self._jobs_source()
            except Exception as e:      # a job source must never take the bridge down
                return [], "job source failed: %s" % type(e).__name__
            jobs = [dataclasses.replace(j, server_id=j.server_id or self.config.server_id) for j in jobs]
            return jobs, problem
        return self.cached("jobs", JOBS_CACHE_S, load)

    def job_rows(self, now=None):
        """(rows, problems). Status is computed fresh from cached job definitions."""
        now = self.now() if now is None else now
        nowdt = self.now_dt(now)
        jobs, problem = self._job_defs()
        rows, problems = [], ([problem] if problem else [])
        dmap = dept_mod.job_department_map(self.departments())
        for job in jobs:
            owner = dept_mod.department_for_job(dmap, job.label)
            if owner and owner != job.department_id:
                job = dataclasses.replace(job, department_id=owner)
            fires, fprob = jobs_mod.read_fire_records(os.path.join(self.jobs_dir, _safe_label(job.label) + ".jsonl"))
            if fprob:
                problems.append("fire records for %s: %d bad line(s)" % (job.label, len(fprob)))
            dups = 0
            try:
                status = jobs_mod.job_status(job, fires, nowdt)
                fstat = jobs_mod.fire_statuses(job, fires, nowdt, lookback=FIRE_LOOKBACK)
                dups = jobs_mod.duplicate_runs(job, fires, nowdt)
            except Exception as e:
                status = jobs_mod.JobStatus("ok", None, "status unavailable: %s" % type(e).__name__)
                fstat = []
            rows.append(JobRow(job, status, fires, fstat, fprob, dups))
        return rows, problems

    def session_crons(self):
        """(crons, problems) from state_dir/session-crons.json (missing file: none)."""
        return self.cached("crons", CRONS_CACHE_S,
                           lambda: jobs_mod.read_session_crons(self.session_crons_path))

    def session_cron_rows(self):
        """Session crons as JobRows for the Jobs API (no schedule; only the expiry is judged)."""
        crons, _ = self.session_crons()
        return [JobRow(jobs_mod.session_cron_job(c, self.config.server_id),
                       jobs_mod.JobStatus("ok", None, "session cron"), [], [], []) for c in crons]

    # ------------------------------------------------------------ live engineers (ps chain)
    def live_engineers(self):
        def load():
            infos = {}
            for s in self.store.sessions():
                if s.exited or not s.pane_id:
                    continue
                try:
                    infos[s.terminal_id] = self.client.pane_process_info(s.pane_id)
                except Exception:
                    continue
            table = procinfo.parse_ps(procinfo.run_ps(self._ps_runner))
            return procinfo.find_engineers(table, procinfo.pane_pid_map(infos))
        return self.cached("live", LIVE_CACHE_S, load)

    # ------------------------------------------------------------ kanban
    def kanban_board(self):
        def load():
            live = [(e.engineer_id, e.brief) for e in self.live_engineers()]
            items, _ = self.waiting_items()
            return kanban.read_board(self.config.agents_root, repos=self.config.repos,
                                     live_sessions=live, waiting_items=items)
        return self.cached("kanban", KANBAN_CACHE_S, load)

    # ------------------------------------------------------------ graph
    def graph(self, finished_24h=False, now=None):
        now = self.now() if now is None else now
        depts = self.departments()
        sessions = self.derive_sessions(now)
        spawn_sets = {}
        for d in depts:
            path = os.path.join(self.config.agents_root, os.path.basename(d.folder), "notes", "spawns.jsonl")
            spawn_sets[d.id] = spawns.load_spawns(path, d.id)
        rows, _ = self.job_rows(now)
        server = self.store.server
        g = self.graph_builder.build(
            now=now, departments=depts, sessions=sessions, workspaces=self.store.workspaces(),
            servers=[server], live_engineers=self.live_engineers(),
            transcripts=self.transcripts.scan(modified_after=now - GRAPH_WINDOW_S - 3600),
            spawns=spawn_sets, jobs=[r.job for r in rows], job_targets={},
            local_server_id=self.config.server_id, window_s=GRAPH_WINDOW_S,
            agents_root=self.config.agents_root)
        data = g.to_dict()
        if not finished_24h:
            data = _drop_finished(data)
        data["finished_24h"] = bool(finished_24h)
        return data

    # ------------------------------------------------------------ journal
    def journal_sources(self):
        jobs, _ = self._job_defs()
        return dict(agents_root=self.config.agents_root, audit_dir=self.config.audit_dir,
                    jobs_dir=self.jobs_dir, alerts_path=self.alerts_path,
                    waiting_dir=self.waiting_dir, job_defs=jobs)

    def journal_today(self):
        return self.tz_now().date().isoformat()

    def tz_now(self, now=None):
        return self.now_dt(now).astimezone(ZoneInfo(self.tz))

    def build_journal(self, date, now=None):
        """Build and STORE (today) or read (past) one day's page. Returns Markdown or None.

        Only the scheduled run (23:55) calls this; the GET route uses `journal_page`."""
        nowdt = self.tz_now(now)
        if date == nowdt.date().isoformat():
            text = journal.build_day(date, journal_dir=self.journal_dir, tz=self.tz, now=nowdt,
                                     **self.journal_sources())
            self.invalidate("journal-today")
            return text
        return journal.read_day(date, self.journal_dir)

    def journal_page(self, date, now=None):
        """One day's page for the API (SR1 F6). Never writes.

        Today: rendered in memory and cached for JOURNAL_CACHE_S seconds (one render at a time,
        so a burst of requests costs one build). Past days: the stored page, or None."""
        nowdt = self.tz_now(now)
        if date != nowdt.date().isoformat():
            return journal.read_day(date, self.journal_dir)

        def render():
            return journal.render_day(date, tz=self.tz, now=nowdt, **self.journal_sources())

        key = "journal-today"
        with self._journal_lock:
            t = time.monotonic()
            with self._cache_lock:
                hit = self._cache.get(key)
            if hit is not None and t - hit[0] < JOURNAL_CACHE_S and hit[1][0] == date:
                return hit[1][1]
            text = render()
            with self._cache_lock:
                self._cache[key] = (time.monotonic(), (date, text))
            return text

    def journal_days(self):
        return journal.list_days(self.journal_dir)

    # ------------------------------------------------------------ devices seen
    def touch(self, caller):
        if caller is not None and caller.device_name:
            with self._seen_lock:
                self._last_seen[caller.device_name] = self.now()

    def last_seen(self):
        """{device name: epoch}: in-memory touches, seeded once from the audit log."""
        if not self._seeded_seen:
            self._seeded_seen = True
            seeded = _seed_last_seen(self.config.audit_dir)
            with self._seen_lock:
                for name, t in seeded.items():
                    self._last_seen.setdefault(name, t)
        with self._seen_lock:
            return dict(self._last_seen)

    # ------------------------------------------------------------ watcher snapshot and tick
    def watcher_snapshot(self, now=None):
        now = self.now() if now is None else now
        rows, _ = self.job_rows(now)
        sid = self.config.server_id
        conds = [watcher.job_condition(sid, r.job, r.status, duplicate_runs=r.duplicates,
                                       department_id=r.job.department_id) for r in rows]
        crons, _ = self.session_crons()
        conds += [watcher.session_cron_condition(sid, c) for c in crons]
        depts = self.departments()
        return watcher.Snapshot(sid, self.derive_sessions(now), conds,
                                self.usage(now), [d.id for d in depts if d.sensitive],
                                jobs_known=self._job_defs()[1] is None,
                                peers=self.peer_conditions(now, rows))

    # ------------------------------------------------------------ peers (W2)
    def peer_conditions(self, now=None, rows=None):
        """One PeerCondition per configured peer. Never blocks on the network."""
        now = self.now() if now is None else now
        if not self.peer_monitor.urls:
            return []
        if rows is None:
            rows, _ = self.job_rows(now)
        mac = self.peer_monitor.mac_id
        mac_jobs = [r.job for r in rows if r.job.server_id == mac]
        try:
            due = peers_mod.any_job_due(mac_jobs, self.now_dt(now))
        except Exception:
            due = False
        with self._peer_lock:
            # mac_queued_since: nothing tracks queued Mac work yet (W2 open question)
            return self.peer_monitor.conditions(now, mac_job_due=due, mac_queued_since=None)

    def poll_peers(self, now=None):
        """Check every peer's /health once (each check may block up to its timeout)."""
        for peer, url in sorted(self.peer_monitor.urls.items()):
            if self._stop.is_set():
                return
            try:
                ok = bool(self._peer_check(url))
            except Exception:
                ok = False
            with self._peer_lock:
                self.peer_monitor.record(peer, ok, self.now() if now is None else now)

    # ------------------------------------------------------------ search (X1)
    def update_search(self):
        """One index update. Never raises; the outcome is kept for /v1/state problems."""
        try:
            self.search_last = self.search.update()
            self.search_problem = self.search.last_problem
        except Exception as e:
            self.search_problem = "search index update failed: %s" % type(e).__name__
        return self.search_last

    def tick_once(self, now=None):
        """One watcher pass (the thread calls this every `tick_s`). Returns the pushes sent."""
        now = self.now() if now is None else now
        self.flow_tick(now)
        return self.watcher.tick(self.watcher_snapshot(now), now)

    def _resolve_spawn_parent(self, rec):
        """Graph node id of a spawn record's parent session, or None."""
        sessions = self.store.sessions()
        for s in sessions:
            if rec.parent_session and s.agent_session == rec.parent_session:
                return flow_mod.session_node(s.server_id, s.terminal_id)
        if rec.parent:
            for s in sessions:
                if rec.parent in (s.pane_id, s.terminal_id):
                    return flow_mod.session_node(s.server_id, s.terminal_id)
        return None

    def flow_tick(self, now=None):
        """Feed the flow tracker from the same sources the graph, waiting and jobs read. Each
        source is guarded on its own: one failing source never stops the others or the watcher."""
        now = self.now() if now is None else now
        flow = self.flow
        try:
            sets = {}
            for d in self.departments():
                path = os.path.join(self.config.agents_root, os.path.basename(d.folder),
                                    "notes", "spawns.jsonl")
                sets[d.id] = spawns.load_spawns(path, d.id)
            flow.observe_spawns(sets, self._resolve_spawn_parent)
        except Exception as e:
            sys.stderr.write("console-bridge: flow spawns failed: %s\n" % type(e).__name__)
        try:
            flow.observe_audit(flow_mod.read_audit_tail(self.config.audit_dir, self.now_dt(now)))
        except Exception as e:
            sys.stderr.write("console-bridge: flow audit failed: %s\n" % type(e).__name__)
        try:
            flow.observe_waiting(self.waiting_items()[0])
        except Exception as e:
            sys.stderr.write("console-bridge: flow waiting failed: %s\n" % type(e).__name__)
        try:
            flow.observe_jobs(self.job_rows(now)[0])
        except Exception as e:
            sys.stderr.write("console-bridge: flow jobs failed: %s\n" % type(e).__name__)

    # ------------------------------------------------------------ lifecycle
    def prime(self):
        """One synchronous read of herdr into the store (no thread). Never raises."""
        try:
            self.store.set_server_info(self.client.ping())
            self.feed.refresh()
            self.store.set_reachable(True)
        except Exception as e:
            self.feed.last_error = str(e)[:200]
            self.store.set_reachable(False)

    def start(self):
        if self._started:
            return
        self._started = True
        self._stop.clear()
        self.feed.start()
        loops = [("console-watcher", self._watch_loop), ("console-journal", self._journal_loop),
                 ("console-search", self._search_loop)]
        if self.peer_monitor.urls:
            loops.append(("console-peers", self._peer_loop))
        for name, fn in loops:
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout=5.0):
        """Stop every thread, close stream sockets, stop observers. Safe to call twice."""
        self._stop.set()
        if self.hub is not None:
            self.hub.shutdown(timeout)
        self.feed.stop(timeout)
        for t in self._threads:
            t.join(timeout)
        self._threads = []
        self._started = False
        try:
            self.search.close()
        except Exception:
            pass

    def _watch_loop(self):
        while not self._stop.wait(self.tick_s):
            try:
                self.tick_once()
            except Exception as e:
                sys.stderr.write("console-bridge: watcher tick failed: %s\n" % type(e).__name__)

    def _peer_loop(self):
        while not self._stop.is_set():
            try:
                self.poll_peers()
            except Exception as e:
                sys.stderr.write("console-bridge: peer poll failed: %s\n" % type(e).__name__)
            if self._stop.wait(self.peer_tick_s):
                return

    def _search_loop(self):
        while not self._stop.is_set():
            self.update_search()
            if self._stop.wait(self.search_tick_s):
                return

    def next_journal_time(self, now=None):
        """Epoch seconds of the next journal run (local `journal_at`)."""
        local = self.tz_now(now)
        target = local.replace(hour=self.journal_at[0], minute=self.journal_at[1], second=0, microsecond=0)
        if target <= local:
            target = (local + timedelta(days=1)).replace(hour=self.journal_at[0],
                                                         minute=self.journal_at[1], second=0, microsecond=0)
        return target.timestamp()

    def _journal_loop(self):
        """Build today's page at `journal_at` local time. Wakes at least every 60 s, so a clock
        change or a stop request is noticed quickly."""
        while not self._stop.is_set():
            target = self.next_journal_time()
            while self.now() < target:
                if self._stop.wait(min(60.0, max(0.05, target - self.now()))):
                    return
            try:
                self.build_journal(self.journal_today())
            except Exception as e:
                sys.stderr.write("console-bridge: journal build failed: %s\n" % type(e).__name__)
            if self._stop.wait(61.0):
                return


# ---------------------------------------------------------------- helpers
def _safe_label(label):
    """A job label as a file name: no path parts."""
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in label)


def _drop_finished(data):
    """Remove engineers that are not running (and satellites that lose their parent)."""
    gone = {n["id"] for n in data["nodes"] if n["kind"] == "engineer" and n.get("state") != "running"}
    edges = [e for e in data["edges"] if e["from"] not in gone and e["to"] not in gone]
    linked = {e["to"] for e in edges if e["kind"] == "started"}
    gone |= {n["id"] for n in data["nodes"] if n["kind"] == "subagent" and n["id"] not in linked}
    nodes = [n for n in data["nodes"] if n["id"] not in gone]
    edges = [e for e in edges if e["from"] not in gone and e["to"] not in gone]
    counts, by_source = {}, {}
    for n in nodes:
        counts[n["kind"]] = counts.get(n["kind"], 0) + 1
    for e in edges:
        k = "%s/%s" % (e["kind"], e["source"])
        by_source[k] = by_source.get(k, 0) + 1
    out = dict(data)
    out.update(nodes=nodes, edges=edges, counts={"nodes": counts, "edges": by_source})
    return out


def _seed_last_seen(audit_dir, max_lines=4000):
    """Newest request time per device from the tail of the audit log (names and times only)."""
    import json
    out = {}
    try:
        files = sorted(n for n in os.listdir(audit_dir) if n.endswith(".jsonl"))[-2:]
    except OSError:
        return out
    for name in files:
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
            dev, ts = rec.get("device"), rec.get("ts")
            if not isinstance(dev, str) or not dev or not isinstance(ts, str):
                continue
            if not (isinstance(rec.get("status"), int) and 200 <= rec["status"] < 300):
                continue
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if t > out.get(dev, 0):
                out[dev] = t
    return out


# ---------------------------------------------------------------- serve
def run_serve(config, out, make_server_fn=None, install_signals=True, runtime_factory=None,
              make_local_server_fn=None):
    """`python3 -m console_bridge serve`: assemble, listen, run until SIGTERM/SIGINT, shut down.

    LS1 (14.32): when `local_socket.enabled`, the local Unix-socket listener runs next to the
    vpn one (same app); a failure to set it up safely stops the start.
    """
    from . import local_socket
    from .server import BindError, describe, make_server
    rt = (runtime_factory or Runtime)(config)
    try:
        srv = (make_server_fn or make_server)(rt.app)
    except BindError as e:
        print("console-bridge: %s" % e, file=sys.stderr)
        return 1
    local = None
    local_log = []          # set-up notes (stale socket removed, folder made): after line one
    if config.local_socket_enabled:
        try:
            local = (make_local_server_fn or local_socket.make_local_server)(
                rt.app, log=local_log.append)
        except local_socket.LocalSocketError as e:
            print("console-bridge: %s" % e, file=sys.stderr)
            srv.server_close()
            return 1
    rt.start()
    local_thread = None
    if local is not None:
        local_thread = threading.Thread(target=local.serve_forever, kwargs={"poll_interval": 0.25},
                                        name="console-local-socket", daemon=True)
        local_thread.start()

    def _quit(signum, frame):
        threading.Thread(target=srv.shutdown, name="console-shutdown", daemon=True).start()

    old = []
    if install_signals and threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            old.append((sig, signal.signal(sig, _quit)))
    print("console-bridge %s: listening on %s (%s); %s" % (
        config.server_id, describe(srv), "read-only" if rt.read_only else "read-write",
        ("local socket: %s" % getattr(local, "path", config.local_socket_path))
        if local is not None else "local socket: off"),
        file=out, flush=True)
    for msg in local_log:
        print(msg, file=out, flush=True)
    if local is not None:
        local.log = lambda msg: print(msg, file=out, flush=True)
    if rt.departments_problem:
        print("console-bridge: %s" % rt.departments_problem, file=out, flush=True)
    try:
        srv.serve_forever(poll_interval=0.25)
    finally:
        if local is not None:
            local.shutdown()
            local_thread.join(5)
            local.server_close()       # unlinks the socket if it is still ours
        rt.stop()
        srv.server_close()
        for sig, handler in old:
            signal.signal(sig, handler)
    return 0
