"""systemd reader: `systemctl --user list-timers --all --output=json` and `systemctl --user show`.

Parsers take text; `run_list_timers()` / `run_show()` are the only functions that run a command
(read-only, `systemctl --user`, with a timeout).

list-timers JSON: [{"next": <us since epoch or 0>, "left": ..., "last": <us>, "passed": ...,
                    "unit": "x.timer", "activates": "x.service"}]
show output: KEY=VALUE lines; timestamps look like "Fri 2026-12-18 01:09:25 UTC" or are empty.
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .jobs import CalendarEntry, Evidence, Job, Schedule

UTC = timezone.utc


class SystemdError(ValueError):
    pass


@dataclass(frozen=True)
class TimerInfo:
    unit: str
    activates: Optional[str]
    next_at: Optional[datetime]   # aware UTC, None when no next elapse
    last_at: Optional[datetime]

    @property
    def label(self):
        return self.unit[:-6] if self.unit.endswith(".timer") else self.unit


def _us(value):
    if value in (None, 0):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SystemdError("bad microsecond timestamp %r" % (value,))
    return datetime.fromtimestamp(value / 1_000_000, tz=UTC)


def parse_list_timers(text):
    """Parse list-timers JSON text into [TimerInfo]. An empty list is fine."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SystemdError("list-timers output is not JSON: %s" % e) from e
    if not isinstance(data, list):
        raise SystemdError("list-timers JSON must be a list")
    out = []
    for i, row in enumerate(data):
        if not isinstance(row, dict) or not isinstance(row.get("unit"), str):
            raise SystemdError("row %d has no unit" % i)
        act = row.get("activates")
        out.append(TimerInfo(row["unit"], act if isinstance(act, str) else None,
                             _us(row.get("next")), _us(row.get("last"))))
    return out


def parse_show(text):
    """Parse `systemctl show` output (one or several units, blank-line separated) into a dict of the first
    unit's properties. Use parse_show_all for several."""
    blocks = parse_show_all(text)
    return blocks[0] if blocks else {}


def parse_show_all(text):
    blocks, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.match(r"^[A-Za-z][A-Za-z0-9]*$", key):
            raise SystemdError("not a KEY=VALUE line: %r" % line[:80])
        cur[key] = value
    if cur:
        blocks.append(cur)
    return blocks


_ABBREV = {"UTC": 0, "GMT": 0, "EST": -5, "EDT": -4, "CST": -6, "CDT": -5,
           "MST": -7, "MDT": -6, "PST": -8, "PDT": -7}
_TS_RE = re.compile(r"^(?:[A-Z][a-z]{2} )?(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(?: (\S+))?$")


def parse_timestamp(value, default_tz="UTC"):
    """`Fri 2026-12-18 01:09:25 UTC` -> aware datetime; ''/'n/a' -> None. Unknown abbreviations use default_tz."""
    v = (value or "").strip()
    if v in ("", "n/a", "0"):
        return None
    m = _TS_RE.match(v)
    if not m:
        raise SystemdError("unrecognised timestamp %r" % value)
    naive = datetime.fromisoformat(m.group(1) + "T" + m.group(2))
    abbr = m.group(3)
    if abbr in _ABBREV:
        return naive.replace(tzinfo=timezone(timedelta(hours=_ABBREV[abbr]))).astimezone(UTC)
    try:
        zone = ZoneInfo(abbr) if abbr and "/" in abbr else ZoneInfo(default_tz)
    except Exception:
        zone = ZoneInfo("UTC")
    return naive.replace(tzinfo=zone).astimezone(UTC)


def parse_service_evidence(show_text, default_tz="UTC"):
    """Evidence from `systemctl --user show <x>.service -p ActiveState,Result,ExecMainStatus,
    ExecMainStartTimestamp,ExecMainExitTimestamp`."""
    p = parse_show(show_text)
    if "ActiveState" not in p:
        raise SystemdError("no ActiveState in show output")
    code = p.get("ExecMainStatus", "")
    started = parse_timestamp(p.get("ExecMainStartTimestamp"), default_tz)
    ended = parse_timestamp(p.get("ExecMainExitTimestamp"), default_tz)
    running = p["ActiveState"] in ("active", "activating", "reloading")
    result = p.get("Result", "")
    exit_code = int(code) if code.lstrip("-").isdigit() else None
    if result not in ("", "success") and exit_code in (None, 0):
        exit_code = 1  # failed for a reason other than an exit status (signal, timeout, ...)
    if started is None:
        exit_code = None
    return Evidence(source="systemd", last_started_at=started, last_ended_at=ended,
                    last_exit_code=exit_code, running=running)


_WD = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _weekdays(spec):
    days = set()
    for part in spec.split(","):
        if ".." in part:
            a, b = part.split("..", 1)
            i, j = _WD[a.lower()[:3]], _WD[b.lower()[:3]]
            days |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        else:
            days.add(_WD[part.lower()[:3]])
    return frozenset(days)


def parse_on_calendar(expr, default_tz="UTC"):
    """Parse the common OnCalendar forms: `[Weekdays] *-*-* HH:MM[:SS] [Zone]`, `daily`.
    Returns a Schedule, or None for anything else (the timer's `next` is still used)."""
    parts = expr.split()
    tz = default_tz
    if parts and "/" in parts[-1]:
        tz = parts.pop()
    weekdays = None
    if parts and re.match(r"^[A-Za-z]{3}", parts[0]) and parts[0].lower() not in ("daily", "hourly", "weekly"):
        try:
            weekdays = _weekdays(parts.pop(0))
        except KeyError:
            return None
    try:
        if len(parts) == 1 and parts[0] == "daily":
            hour, minute = 0, 0
        elif len(parts) == 2 and parts[0] == "*-*-*":
            m = re.match(r"^(\d{2}):(\d{2})(?::00)?$", parts[1])
            if not m:
                return None
            hour, minute = int(m.group(1)), int(m.group(2))
        else:
            return None
        ZoneInfo(tz)
    except Exception:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return Schedule(tz, (CalendarEntry(hour, minute, weekdays),))


_CAL_RE = re.compile(r"OnCalendar=(.+?)\s*;")


def parse_timer_calendars(show_text, default_tz="UTC"):
    """From `show <x>.timer -p TimersCalendar` -> Schedule or None."""
    p = parse_show(show_text)
    m = _CAL_RE.search(p.get("TimersCalendar", ""))
    return parse_on_calendar(m.group(1), default_tz) if m else None


def timer_to_job(info, schedule=None, evidence=None):
    """Build a Job from a TimerInfo (+ optional schedule and service evidence)."""
    return Job(label=info.label, kind="systemd", schedule=schedule,
               next_expected_at=info.next_at, evidence=evidence)


def system_tz_name():
    tz = os.environ.get("TZ")
    if tz:
        return tz.lstrip(":")
    try:
        with open("/etc/timezone", "r", encoding="utf-8") as f:
            return f.read().strip() or "UTC"
    except OSError:
        return "UTC"


def _run(args, timeout=10):
    r = subprocess.run(["systemctl", "--user"] + args, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise SystemdError("systemctl --user %s failed: %s" % (" ".join(args), r.stderr.strip()[:200]))
    return r.stdout


def run_list_timers():
    """Run `systemctl --user list-timers --all --output=json` (read-only) and return its text."""
    return _run(["list-timers", "--all", "--output=json"])


def run_show(unit, props):
    """Run `systemctl --user show <unit> -p <props>` (read-only) and return its text."""
    if not re.match(r"^[A-Za-z0-9_.@:-]+$", unit):
        raise SystemdError("bad unit name")
    return _run(["show", unit, "-p", ",".join(props)])
