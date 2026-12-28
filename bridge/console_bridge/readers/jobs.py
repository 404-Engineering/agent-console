"""Jobs: schedules, fire records and the status rule (plan sections 3 and 6; decision 14.5).

FIRE RECORD FORMAT (v1)
-----------------------
One JSON object per line in ~/.local/state/agent-console/jobs/<label>.jsonl, appended by the
job wrapper (`agent-console-job`). Times are ISO 8601 WITH a UTC offset (e.g.
"2026-12-18T09:35:02-05:00"); a line without an offset is malformed.

  start: {"v":1,"event":"start","run_id":"<unique>","at":"<time>","expected_at":"<time>"?,"host":"linux"?}
  end:   {"v":1,"event":"end","run_id":"<same>","at":"<time>","exit_code":0,"result":"ok"?}
  skip:  {"v":1,"event":"skip","at":"<time>","expected_at":"<time>"?,"reason":"late"}   (a guard refused the run)

`run_id` ties an end to its start. An end line with no start still counts as evidence of a run.
Bad lines are returned as problems and never raise.

STATUS RULE
-----------
For every expected fire E (from the schedule) the bridge decides:
  * a start was recorded (or systemd/launchd evidence shows a run):
      - no end yet                         -> running  (failed "no end record" after `stale_run` seconds)
      - exit code != 0                     -> failed
      - exit 0 and started <= E + grace    -> ok
      - exit 0 and started  > E + grace    -> late     (it ran, but late: plan section 6, "evidence turns up later")
  * no start, now <= E + grace             -> still waiting (job status falls back to the previous fire)
  * no start, now > E + grace, or a `skip` record -> missed   (plan section 6: grace default 10 min)
    If evidence of a run turns up later (started after E + grace) the fire becomes `late`; the
    watcher then resolves the "missed" alert with a quiet note.
A start is assigned to the latest expected fire at or before it (one minute of early tolerance).
The job's status is the status of the latest fire with E <= now (excluding one still inside its grace
window). Weekends follow the schedule's weekday set, so a Friday run stays the latest fire until Monday.
Launchd evidence (`runs`, `last exit code`, `state`) has no timestamps, so it is a weaker fallback:
used only when no fire record or systemd timestamp covers the latest fire.

LAUNCHD RUNS-INCREASE EVIDENCE (LJ2, D2)
----------------------------------------
`launchctl print` gives a run counter (`runs`) but no times. The launchd reader keeps the last
`runs` per label in a small state file and, when a poll sees the counter go UP, records an
observation: "a run started, seen at this poll's time" (source "launchd-runs"; exit code = the
job's `last exit code`, or none while it is running). Observations enter the rule above as starts
(an observation is an instant: start and end at the poll time), with these differences:
  * An observation can be late by up to one poll interval (the run happened some time since the
    previous poll). So an observed run counts `ok`, not `late`, if the observation is no later than
    E + grace + one poll interval (`Evidence.poll_slack`, carried on the Fire as `slack`).
  * Fire records win: if any real fire record (or systemd timestamp) is assigned to an expected
    fire, the observations for it are ignored.
  * First poll (no stored value) infers nothing; a decrease (launchd restarted, job reloaded)
    resets the stored value silently.
  * A non-zero `last exit code` at the observation gives `failed`.
With no fire records and no observation, a launchd calendar job is `missed` once now > E + grace.
"""
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

DEFAULT_GRACE = timedelta(minutes=10)
DEFAULT_STALE_RUN = timedelta(hours=6)
_EARLY = timedelta(minutes=1)
_DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
UTC = timezone.utc


# ---------------------------------------------------------------- schedules
@dataclass(frozen=True)
class CalendarEntry:
    """One calendar rule. None means "any". weekdays use Python numbering (0 = Monday)."""
    hour: Optional[int]
    minute: Optional[int]
    weekdays: Optional[frozenset] = None
    monthdays: Optional[frozenset] = None
    months: Optional[frozenset] = None


@dataclass(frozen=True)
class Schedule:
    tz: str
    entries: tuple

    def _zone(self):
        return ZoneInfo(self.tz)

    def _day_fires(self, day, zone):
        """Aware datetimes (in `zone`) at which entries fire on calendar date `day`."""
        stamps = set()
        for e in self.entries:
            if e.weekdays is not None and day.weekday() not in e.weekdays:
                continue
            if e.monthdays is not None and day.day not in e.monthdays:
                continue
            if e.months is not None and day.month not in e.months:
                continue
            hours = range(24) if e.hour is None else (e.hour,)
            minutes = range(60) if e.minute is None else (e.minute,)
            for h in hours:
                for m in minutes:
                    naive = datetime(day.year, day.month, day.day, h, m, tzinfo=zone)
                    # Round-trip through UTC so a time inside a spring-forward gap
                    # lands on the real instant (02:30 -> 03:30 EDT) and stays unique.
                    stamps.add(naive.astimezone(UTC))
        return sorted(s.astimezone(zone) for s in stamps)

    def fires_between(self, start, end):
        """All expected fires t with start <= t <= end (aware datetimes in the schedule's zone)."""
        zone = self._zone()
        day = (start.astimezone(zone) - timedelta(days=1)).date()
        last = (end.astimezone(zone) + timedelta(days=1)).date()
        out = []
        while day <= last:
            out.extend(t for t in self._day_fires(day, zone) if start <= t <= end)
            day += timedelta(days=1)
        return out

    def next_after(self, now, horizon_days=400):
        """First expected fire strictly after `now`, or None within `horizon_days`."""
        zone = self._zone()
        day = now.astimezone(zone).date()
        for _ in range(horizon_days + 1):
            for t in self._day_fires(day, zone):
                if t > now:
                    return t
            day += timedelta(days=1)
        return None

    def previous_fire(self, now, horizon_days=400):
        """Latest expected fire at or before `now`, or None."""
        zone = self._zone()
        day = now.astimezone(zone).date()
        for _ in range(horizon_days + 1):
            cands = [t for t in self._day_fires(day, zone) if t <= now]
            if cands:
                return cands[-1]
            day -= timedelta(days=1)
        return None

    def describe(self):
        """Short text such as '09:35 Mon-Fri' or '02:30 daily'."""
        groups = {}
        for e in self.entries:
            when = "%s:%s" % ("**" if e.hour is None else "%02d" % e.hour,
                              "**" if e.minute is None else "%02d" % e.minute)
            groups.setdefault(when, set())
            days = set(range(7)) if e.weekdays is None else set(e.weekdays)
            groups[when] |= days
        parts = []
        for when in sorted(groups):
            parts.append("%s %s" % (when, _describe_days(groups[when])))
        return "; ".join(parts) + " " + self.tz.split("/")[-1].replace("_", " ")


def _describe_days(days):
    if days == set(range(7)):
        return "daily"
    ordered = sorted(days)
    if ordered == list(range(ordered[0], ordered[-1] + 1)) and len(ordered) > 2:
        return "%s-%s" % (_DAY_NAMES[ordered[0]], _DAY_NAMES[ordered[-1]])
    return ",".join(_DAY_NAMES[d] for d in ordered)


# ---------------------------------------------------------------- job model
@dataclass(frozen=True)
class Evidence:
    """What launchd or systemd says about the job's runs (all fields optional)."""
    source: str                                  # "launchd" | "systemd"
    last_started_at: Optional[datetime] = None   # aware; systemd only
    last_ended_at: Optional[datetime] = None
    last_exit_code: Optional[int] = None
    running: bool = False
    runs: Optional[int] = None                   # launchd run counter
    # LJ2: launchd "runs went up" observations, ((aware poll time, exit code or None), ...), newest last.
    observations: tuple = ()
    poll_slack: timedelta = timedelta(0)         # an observation may be late by at most this


@dataclass(frozen=True)
class Job:
    label: str
    kind: str                                    # "launchd" | "systemd" | "session-cron"
    schedule: Optional[Schedule]
    next_expected_at: Optional[datetime]
    grace: timedelta = DEFAULT_GRACE
    command: Optional[tuple] = None
    server_id: Optional[str] = None
    department_id: Optional[str] = None
    evidence: Optional[Evidence] = None
    expires_at: Optional[datetime] = None        # session crons only (aware)

    @property
    def schedule_text(self):
        return self.schedule.describe() if self.schedule else None


@dataclass(frozen=True)
class Fire:
    run_id: Optional[str]
    expected_at: Optional[datetime]
    started_at: Optional[datetime]
    ended_at: Optional[datetime]
    exit_code: Optional[int]
    skipped: bool = False
    reason: Optional[str] = None
    host: Optional[str] = None
    observed: bool = False                       # LJ2: a launchd runs-increase observation
    slack: timedelta = timedelta(0)              # extra lateness allowed before `late` (observations)

    @property
    def when(self):
        return self.started_at or self.ended_at


@dataclass(frozen=True)
class FireStatus:
    expected_at: datetime
    status: str            # ok | running | late | missed | failed
    detail: str
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    exit_code: Optional[int] = None


@dataclass(frozen=True)
class JobStatus:
    status: str
    expected_at: Optional[datetime]
    detail: str
    fire: Optional[FireStatus] = None


# ------------------------------------------------------------ fire records
def _aware(text, name):
    if not isinstance(text, str):
        raise ValueError("%r must be an ISO time string" % name)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("%r has no UTC offset" % name)
    return dt


def parse_fire_line(line):
    """Parse one JSONL line into ("start"|"end"|"skip", Fire). ValueError if malformed."""
    obj = json.loads(line)
    if not isinstance(obj, dict) or obj.get("v") != 1:
        raise ValueError("not a v1 record")
    event = obj.get("event")
    at = _aware(obj.get("at"), "at")
    expected = _aware(obj["expected_at"], "expected_at") if obj.get("expected_at") is not None else None
    run_id = obj.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id):
        raise ValueError("run_id must be a non-empty string")
    host = obj.get("host") if isinstance(obj.get("host"), str) else None
    if event == "start":
        if run_id is None:
            raise ValueError("start without run_id")
        return event, Fire(run_id, expected, at, None, None, host=host)
    if event == "end":
        if run_id is None:
            raise ValueError("end without run_id")
        code = obj.get("exit_code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise ValueError("end without integer exit_code")
        return event, Fire(run_id, expected, None, at, code, host=host)
    if event == "skip":
        reason = obj.get("reason")
        return event, Fire(run_id, expected, None, at, None, skipped=True,
                           reason=reason if isinstance(reason, str) else None, host=host)
    raise ValueError("unknown event %r" % (event,))


def parse_fire_records(text):
    """Return (fires, problems). problems = [(line_number, reason)]. Ends are merged into starts."""
    starts, order, skips, orphans, problems = {}, [], [], [], []
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            event, fire = parse_fire_line(line)
        except (ValueError, KeyError, TypeError) as e:  # JSONDecodeError is a ValueError
            problems.append((n, str(e)))
            continue
        if event == "start":
            if fire.run_id in starts:
                problems.append((n, "duplicate start for run_id %r" % fire.run_id))
                continue
            starts[fire.run_id] = fire
            order.append(fire.run_id)
        elif event == "end":
            s = starts.get(fire.run_id)
            if s is not None and s.ended_at is None:
                starts[fire.run_id] = Fire(s.run_id, s.expected_at or fire.expected_at, s.started_at,
                                           fire.ended_at, fire.exit_code, host=s.host or fire.host)
            else:
                orphans.append(fire)
        else:
            skips.append(fire)
    fires = [starts[r] for r in order] + orphans + skips
    fires.sort(key=lambda f: f.when)
    return fires, problems


def read_fire_records(path):
    """Read a jobs/<label>.jsonl file. A missing file is ([], [])."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return parse_fire_records(f.read())
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError) as e:
        return [], [(0, "cannot read: %s" % e)]


# ------------------------------------------------------------ status rule
def _fires_from_evidence(evidence):
    """Synthetic Fires from systemd timestamps, or from launchd runs-increase observations (LJ2)."""
    if evidence is not None and evidence.observations:
        return [Fire(None, None, at, at, code, observed=True, slack=evidence.poll_slack)
                for at, code in evidence.observations]
    if evidence is None or evidence.last_started_at is None:
        return []
    ended = evidence.last_ended_at
    if evidence.running:
        ended = None
    return [Fire(None, None, evidence.last_started_at, ended,
                 None if ended is None else (evidence.last_exit_code if evidence.last_exit_code is not None else 0))]


def _assign(expected, fires):
    """Map each expected time to its fires.

    A fire with `expected_at` goes to the expected time within a minute of it; otherwise (or if
    none matches) it goes to the latest expected time at or before its own time (+1 min early).
    """
    out = {e: [] for e in expected}
    for f in fires:
        slot = None
        if f.expected_at is not None:
            slot = next((e for e in expected if abs(e - f.expected_at) < timedelta(minutes=1)), None)
        if slot is None:
            for e in expected:
                if e <= f.when + _EARLY:
                    slot = e
                else:
                    break
        if slot is not None:
            out[slot].append(f)
    return out


def evaluate_fire(e, fires, now, job, stale_run=DEFAULT_STALE_RUN):
    """Status of expected fire `e` given the fire records assigned to it (may be empty)."""
    ran = [f for f in fires if not f.skipped]
    if ran:
        f = ran[-1]
        started = f.started_at or f.ended_at
        if f.started_at is not None and f.ended_at is None:
            if now - f.started_at > stale_run:
                return FireStatus(e, "failed", "started but no end record after %s" % stale_run, f.started_at)
            return FireStatus(e, "running", "running since %s" % f.started_at.isoformat(), f.started_at)
        if f.exit_code not in (0, None):
            return FireStatus(e, "failed", "exit code %s" % f.exit_code, f.started_at, f.ended_at, f.exit_code)
        if started > e + job.grace + f.slack:
            late_by = started - e
            return FireStatus(e, "late", "ran %s late" % late_by, f.started_at, f.ended_at, f.exit_code)
        return FireStatus(e, "ok", "ran on time", f.started_at, f.ended_at, f.exit_code)
    if any(f.skipped for f in fires):
        reason = next((f.reason for f in fires if f.skipped and f.reason), "guard refused")
        return FireStatus(e, "missed", "skipped: %s" % reason)
    if now <= e + job.grace:
        return FireStatus(e, "ok", "due, within grace")  # caller treats this as "waiting"
    return FireStatus(e, "missed", "no evidence of a run %s after the expected time" % (now - e))


def fire_statuses(job, fires, now, lookback=timedelta(days=8), stale_run=DEFAULT_STALE_RUN):
    """Status of every expected fire in (now - lookback, now], oldest first."""
    if job.schedule is None:
        return []
    expected = job.schedule.fires_between(now - lookback, now)
    all_fires = list(fires) + _fires_from_evidence(job.evidence)
    assigned = _assign(expected, sorted(all_fires, key=lambda f: f.when))
    for e in expected:                       # LJ2: real records win over launchd observations
        if any(not f.observed for f in assigned[e]):
            assigned[e] = [f for f in assigned[e] if not f.observed]
    return [evaluate_fire(e, assigned[e], now, job, stale_run) for e in expected]


def job_status(job, fires, now, lookback=timedelta(days=8), stale_run=DEFAULT_STALE_RUN):
    """Overall JobStatus. `now` must be an aware datetime; nothing reads the clock."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if job.schedule is None:
        # No schedule: judge by the newest fire record only (running / failed / ok).
        ran = [f for f in fires if not f.skipped]
        if not ran:
            return JobStatus("ok", None, "no schedule and no fire records")
        f = ran[-1]
        if f.started_at is not None and f.ended_at is None:
            if now - f.started_at > stale_run:
                return JobStatus("failed", None, "started but no end record")
            return JobStatus("running", None, "running since %s" % f.started_at.isoformat())
        if f.exit_code not in (0, None):
            return JobStatus("failed", None, "exit code %s" % f.exit_code)
        return JobStatus("ok", None, "last run ended with exit code 0")
    statuses = fire_statuses(job, fires, now, lookback, stale_run)
    if not statuses:
        return JobStatus("ok", None, "no expected fire in the last %s" % lookback)
    latest = statuses[-1]
    waiting = (latest.detail == "due, within grace")
    if waiting:
        if len(statuses) > 1:
            prev = statuses[-2]
            return JobStatus(prev.status, latest.expected_at,
                             "latest fire %s is due (within grace); previous: %s" % (
                                 latest.expected_at.isoformat(), prev.detail), prev)
        return JobStatus("ok", latest.expected_at, latest.detail, latest)
    status, detail = latest.status, latest.detail
    # Weaker launchd evidence: only if nothing timestamped covers the latest fire.
    ev = job.evidence
    if ev is not None and ev.source == "launchd" and status in ("late", "missed"):
        if ev.running:
            return JobStatus("running", latest.expected_at, "launchd reports the job running", latest)
        if ev.last_exit_code not in (None, 0):
            return JobStatus("failed", latest.expected_at,
                             "launchd last exit code %s (no fire record)" % ev.last_exit_code, latest)
    return JobStatus(status, latest.expected_at, detail, latest)


# ------------------------------------------------------------ duplicate runs
def duplicate_runs(job, fires, now, lookback=timedelta(days=8)):
    """How many separate runs (fire records, distinct run ids) cover the latest expected fire.

    Plan section 6: two fire records for one expected fire is a "duplicate". Only fire records
    count (not launchd/systemd evidence, which is one summary). Returns 0 when the job has no
    schedule or no expected fire yet. 2 or more means duplicate.
    """
    if job.schedule is None:
        return 0
    expected = job.schedule.fires_between(now - lookback, now)
    if not expected:
        return 0
    ran = [f for f in fires if not f.skipped]
    assigned = _assign(expected, sorted(ran, key=lambda f: f.when))
    runs = assigned[expected[-1]]
    return len({f.run_id or ("t", f.when) for f in runs})


# ------------------------------------------------------------ session crons
SESSION_CRONS_PATH = "~/.local/state/agent-console/session-crons.json"


@dataclass(frozen=True)
class SessionCron:
    label: str
    department: Optional[str]
    created_at: float            # epoch seconds
    expires_at: float


def _epoch(value, name):
    """Accept epoch seconds or an ISO string with a UTC offset."""
    if isinstance(value, bool):
        raise ValueError("%r must be a time" % name)
    if isinstance(value, (int, float)):
        return float(value)
    return _aware(value, name).timestamp()


def read_session_crons(path):
    """Optional file written by launchers: a JSON list of
    {label, department, created_at, expires_at}. A missing file is ([], []).
    Returns (crons, problems); a bad entry is skipped and named in problems, never raised."""
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as e:
        return [], ["session-crons file unreadable: %s" % e]
    if isinstance(data, dict) and isinstance(data.get("crons"), list):
        data = data["crons"]
    if not isinstance(data, list):
        return [], ["session-crons file must hold a list"]
    crons, problems = [], []
    for i, raw in enumerate(data):
        try:
            if not isinstance(raw, dict):
                raise ValueError("entry must be an object")
            label = raw.get("label")
            if not isinstance(label, str) or not label.strip():
                raise ValueError("label must be a non-empty string")
            dept = raw.get("department")
            if dept is not None and not isinstance(dept, str):
                raise ValueError("department must be a string")
            created = _epoch(raw.get("created_at"), "created_at")
            expires = _epoch(raw.get("expires_at"), "expires_at")
            crons.append(SessionCron(label, dept, created, expires))
        except (ValueError, TypeError) as e:
            problems.append("entry %d: %s" % (i, e))
    return crons, problems


def session_cron_job(cron, server_id=None):
    """A Job (kind session-cron, no schedule) so the Jobs screen can list it with its expiry."""
    return Job(label=cron.label, kind="session-cron", schedule=None, next_expected_at=None,
               server_id=server_id, department_id=cron.department,
               expires_at=datetime.fromtimestamp(cron.expires_at, UTC))
