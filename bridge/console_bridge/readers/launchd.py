"""launchd reader: plists and `launchctl print` text (the Linux server has no launchd; tests use fixtures).

parse_plist(data)        -> Job (kind "launchd") from plist bytes
parse_launchctl_print(t) -> Evidence (runs, last exit code, state)
Schedules are read in the configured zone (default America/New_York). Only calendar jobs get a schedule; a plist with
StartInterval or no schedule gets schedule None (status then comes from evidence only).
"""
import json
import os
import plistlib
import re
import subprocess
import tempfile
import threading
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from .jobs import CalendarEntry, Evidence, Job, Schedule

TZ = "America/New_York"


class LaunchdError(ValueError):
    pass


def _weekday(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 7:
        raise LaunchdError("Weekday must be 0-7, got %r" % (value,))
    return (value - 1) % 7  # launchd: 0 and 7 are Sunday, 1 is Monday -> Python Monday=0


def _int_in(d, key, lo, hi):
    if key not in d:
        return None
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise LaunchdError("%s must be an integer %d-%d, got %r" % (key, lo, hi, v))
    return v


def _entry(d):
    if not isinstance(d, dict):
        raise LaunchdError("StartCalendarInterval entries must be dictionaries")
    unknown = set(d) - {"Minute", "Hour", "Day", "Weekday", "Month"}
    if unknown:
        raise LaunchdError("unknown StartCalendarInterval keys: %s" % ", ".join(sorted(unknown)))
    wd = _int_in(d, "Weekday", 0, 7)
    day = _int_in(d, "Day", 1, 31)
    month = _int_in(d, "Month", 1, 12)
    return CalendarEntry(
        hour=_int_in(d, "Hour", 0, 23), minute=_int_in(d, "Minute", 0, 59),
        weekdays=None if wd is None else frozenset((_weekday(wd),)),
        monthdays=None if day is None else frozenset((day,)),
        months=None if month is None else frozenset((month,)),
    )


def parse_calendar(value, tz_name=TZ):
    """StartCalendarInterval (one dict or a list of dicts) -> Schedule."""
    items = [value] if isinstance(value, dict) else value
    if not isinstance(items, list) or not items:
        raise LaunchdError("StartCalendarInterval must be a dictionary or a non-empty list")
    return Schedule(tz_name, tuple(_entry(d) for d in items))


def parse_plist(data, now=None, tz_name=TZ):
    """Parse plist bytes into a Job. `now` (aware datetime) fills next_expected_at when given.
    `tz_name` is the zone the StartCalendarInterval times are read in (default America/New_York)."""
    try:
        plist = plistlib.loads(data)
    except Exception as e:  # plistlib raises several types (InvalidFileException, ExpatError, ...)
        raise LaunchdError("not a valid plist: %s" % e) from e
    if not isinstance(plist, dict):
        raise LaunchdError("plist top level must be a dictionary")
    label = plist.get("Label")
    if not isinstance(label, str) or not label:
        raise LaunchdError("plist has no Label")
    args = plist.get("ProgramArguments")
    if args is None and isinstance(plist.get("Program"), str):
        args = [plist["Program"]]
    if args is not None and (not isinstance(args, list) or not all(isinstance(a, str) for a in args)):
        raise LaunchdError("ProgramArguments must be a list of strings")
    schedule = parse_calendar(plist["StartCalendarInterval"], tz_name) if "StartCalendarInterval" in plist else None
    nxt = schedule.next_after(now.astimezone(ZoneInfo(tz_name))) if (schedule and now is not None) else None
    return Job(label=label, kind="launchd", schedule=schedule, next_expected_at=nxt,
               command=tuple(args) if args else None)


_STATE_RE = re.compile(r"^\s*state = (.+?)\s*$", re.M)
_RUNS_RE = re.compile(r"^\s*runs = (\d+)\s*$", re.M)
_EXIT_RE = re.compile(r"^\s*last exit code = (\(never exited\)|-?\d+)\s*$", re.M)


def parse_launchctl_print(text):
    """Parse `launchctl print gui/<uid>/<label>` text into Evidence (first occurrence of each field)."""
    if not isinstance(text, str) or "=" not in text:
        raise LaunchdError("not launchctl print output")
    state = _STATE_RE.search(text)
    runs = _RUNS_RE.search(text)
    code = _EXIT_RE.search(text)
    if not (state or runs or code):
        raise LaunchdError("no state, runs or last exit code found")
    exit_code = None
    if code and code.group(1) != "(never exited)":
        exit_code = int(code.group(1))
    return Evidence(source="launchd", last_exit_code=exit_code,
                    running=bool(state and state.group(1).strip() == "running"),
                    runs=int(runs.group(1)) if runs else None)


def with_evidence(job, evidence):
    from dataclasses import replace
    return replace(job, evidence=evidence)


LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PRINT_TIMEOUT_S = 5
PRINT_MAX_BYTES = 256 * 1024


def print_argv(uid, label):
    """The one launchctl command this bridge runs: read-only `print` of one loaded job."""
    if not LABEL_RE.match(label) or isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
        raise LaunchdError("bad label or uid for launchctl print")
    return ["launchctl", "print", "gui/%d/%s" % (uid, label)]


def run_launchctl_print(uid, label, timeout=PRINT_TIMEOUT_S):
    """Run `launchctl print gui/<uid>/<label>`: argv list, no shell, no stdin, 5 s timeout, stdout
    capped at 256 KiB. Returns the text, or None when the job is not loaded (non-zero exit).
    subprocess.run kills only its own child on timeout (TimeoutExpired propagates)."""
    r = subprocess.run(print_argv(uid, label), stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=timeout)
    if r.returncode != 0:
        return None
    return r.stdout[:PRINT_MAX_BYTES].decode("utf-8", "replace")


# ------------------------------------------------------------ runs-increase evidence (LJ2, D2)
# `launchctl print` has a run counter but no times. The bridge keeps the last `runs` per label in
# its OWN state file, <state_dir>/launchd-runs.json:
#   {"<label>": {"runs": N, "seen_at": "<ISO time with offset>",
#                "observations": [{"at": "<ISO>", "exit_code": 0|null, "source": "launchd-runs"}, ...]}}
# A poll that sees `runs` go UP records one observation at the poll's time. First sight stores the
# value and infers nothing; a decrease (launchd restarted, job reloaded) resets it silently.
RUNS_STATE_NAME = "launchd-runs.json"
RUNS_SOURCE = "launchd-runs"
MAX_OBSERVATIONS = 20
runs_lock = threading.Lock()


def load_runs_state(path):
    """(state dict, problem or None). A missing file is ({}, None); a corrupt one is ({}, note)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("not an object")
        state = {}
        for label, ent in raw.items():
            if not isinstance(ent, dict):
                raise ValueError("bad entry")
            runs = ent.get("runs")
            if isinstance(runs, bool) or not isinstance(runs, int) or runs < 0:
                raise ValueError("bad runs")
            if datetime.fromisoformat(ent["seen_at"]).tzinfo is None:
                raise ValueError("no offset")
            obs = []
            for o in ent.get("observations", []):
                code = o.get("exit_code")
                if datetime.fromisoformat(o["at"]).tzinfo is None or (
                        code is not None and (isinstance(code, bool) or not isinstance(code, int))):
                    raise ValueError("bad observation")
                obs.append({"at": o["at"], "exit_code": code, "source": RUNS_SOURCE})
            state[label] = {"runs": runs, "seen_at": ent["seen_at"],
                            "observations": obs[-MAX_OBSERVATIONS:]}
        return state, None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, "launchd runs state file unreadable or corrupt: ignored"


def save_runs_state(path, state):
    """Atomic write: temp file in the same folder, mode 0600, then rename."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".launchd-runs-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def apply_runs(state, label, evidence, now):
    """Update `state` (in place) for one label from this poll's evidence. Returns True if a run
    increase was observed. First sight infers nothing; a decrease resets silently."""
    if evidence is None or evidence.runs is None:
        return False
    ent = state.get(label)
    stamp = now.isoformat()
    if ent is None:
        state[label] = {"runs": evidence.runs, "seen_at": stamp, "observations": []}
        return False
    increased = evidence.runs > ent["runs"]
    if increased:
        code = None if evidence.running else evidence.last_exit_code
        ent["observations"] = (ent["observations"] + [
            {"at": stamp, "exit_code": code, "source": RUNS_SOURCE}])[-MAX_OBSERVATIONS:]
    ent["runs"] = evidence.runs
    ent["seen_at"] = stamp
    return increased


def evidence_with_observations(evidence, state, label, poll_slack):
    """Evidence carrying the label's stored observations (as aware datetimes)."""
    ent = state.get(label)
    if evidence is None or not ent or not ent["observations"]:
        return evidence
    obs = tuple((datetime.fromisoformat(o["at"]), o["exit_code"]) for o in ent["observations"])
    return replace(evidence, observations=obs, poll_slack=poll_slack)
