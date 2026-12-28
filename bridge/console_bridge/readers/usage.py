"""Usage reader (plan section 3 UsageReading, section 6 usage floors).

Reads ~/.local/state/agent-console/usage.json, written by
tools/statusline/usage-recorder.py:
    {"time": <epoch s>, "five_hour_pct": n, "weekly_pct": n,
     "five_hour_resets_at": ..., "weekly_resets_at": ..., "source": "...", "session_id": "..."}
Either percentage may be null.

States: "no_source" (missing, unreadable or corrupt file), "stale" (older than
`stale_after` seconds, default 30 minutes; usage is then unknown) and "ok".
`at_floor` lists the floors reached (">=": "weekly" at 85, "five_hour" at 80 by
default). `pause_recommended` is true only for a fresh reading at a floor: a stale
reading never triggers a pause on its own.
"""
import json
import math
import os
import tempfile
from dataclasses import dataclass
from typing import Optional

DEFAULT_STALE_AFTER = 30 * 60
DEFAULT_WEEKLY_FLOOR = 85.0
DEFAULT_FIVE_HOUR_FLOOR = 80.0


@dataclass(frozen=True)
class UsageReading:
    taken_at: float
    five_hour_pct: Optional[float]
    weekly_pct: Optional[float]
    five_hour_resets_at: Optional[object]
    weekly_resets_at: Optional[object]
    source: Optional[str]


@dataclass(frozen=True)
class UsageStatus:
    state: str                       # "no_source" | "stale" | "ok"
    reading: Optional[UsageReading]
    age_seconds: Optional[float]
    at_floor: tuple                  # subset of ("weekly", "five_hour")
    pause_recommended: bool
    problem: Optional[str] = None    # why "no_source", if known


def _pct(value, name):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("%s must be a non-negative number or null" % name)
    return float(value)


def parse_usage(data):
    """Turn decoded JSON into a UsageReading; ValueError if it is not one."""
    if not isinstance(data, dict):
        raise ValueError("usage file must hold an object")
    taken = data.get("time")
    if isinstance(taken, bool) or not isinstance(taken, (int, float)) or not math.isfinite(taken):
        raise ValueError("'time' must be a number")
    five = _pct(data.get("five_hour_pct"), "five_hour_pct")
    week = _pct(data.get("weekly_pct"), "weekly_pct")
    if five is None and week is None:
        raise ValueError("no percentages in reading")
    source = data.get("source")
    return UsageReading(float(taken), five, week, data.get("five_hour_resets_at"),
                        data.get("weekly_resets_at"), source if isinstance(source, str) else None)


def floors_reached(reading, weekly_floor=DEFAULT_WEEKLY_FLOOR, five_hour_floor=DEFAULT_FIVE_HOUR_FLOOR):
    hit = []
    if reading.weekly_pct is not None and reading.weekly_pct >= weekly_floor:
        hit.append("weekly")
    if reading.five_hour_pct is not None and reading.five_hour_pct >= five_hour_floor:
        hit.append("five_hour")
    return tuple(hit)


def read_usage(path, now, stale_after=DEFAULT_STALE_AFTER,
               weekly_floor=DEFAULT_WEEKLY_FLOOR, five_hour_floor=DEFAULT_FIVE_HOUR_FLOOR):
    """Read `path` and return a UsageStatus. `now` is epoch seconds (passed in)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        reading = parse_usage(data)
    except FileNotFoundError:
        return UsageStatus("no_source", None, None, (), False, "file missing")
    except (OSError, ValueError) as e:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return UsageStatus("no_source", None, None, (), False, "unreadable or corrupt: %s" % e)
    age = now - reading.taken_at
    hit = floors_reached(reading, weekly_floor, five_hour_floor)
    stale = age > stale_after or age < -stale_after  # a far-future time is not trustworthy either
    if stale:
        return UsageStatus("stale", reading, age, hit, False)
    return UsageStatus("ok", reading, age, hit, bool(hit))


# ------------------------------------------------------------------ pause flag
DEFAULT_PAUSE_PATH = "~/.local/state/agent-console/usage-pause"


def is_paused(path=DEFAULT_PAUSE_PATH):
    """True while the pause flag file exists. For launchers and the API; never raises."""
    return os.path.exists(os.path.expanduser(path))


def read_pause(path=DEFAULT_PAUSE_PATH):
    """The flag's contents ({reason, reading_time, floors}), or None if not paused.
    A flag that exists but cannot be parsed still means paused: {"reason": "unreadable flag"}."""
    path = os.path.expanduser(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    return {"reason": "unreadable flag"} if os.path.exists(path) else None


class PauseFlag:
    """Sets and clears the pause flag from a UsageStatus.

    * fresh reading at a floor            -> flag written (rewritten if the floors change)
    * fresh reading under both floors     -> flag removed
    * stale or no-source reading          -> the flag is left exactly as it is
    """

    def __init__(self, path=DEFAULT_PAUSE_PATH):
        self.path = os.path.expanduser(path)

    def is_paused(self):
        return is_paused(self.path)

    def apply(self, status, now):
        """Returns "set", "updated", "cleared" or None (no change)."""
        if status is None or status.state != "ok" or status.reading is None:
            return None
        if status.at_floor:
            r = status.reading
            content = {
                "reason": "usage floor reached: " + ", ".join(
                    "5-hour %s%%" % round(r.five_hour_pct) if f == "five_hour" else "weekly %s%%" % round(r.weekly_pct)
                    for f in status.at_floor),
                "reading_time": r.taken_at,
                "floors": list(status.at_floor),
                "set_at": now,
            }
            existed = os.path.exists(self.path)
            old = read_pause(self.path) if existed else None
            if existed and old and old.get("floors") == content["floors"] and "set_at" in old:
                content["set_at"] = old["set_at"]
            if old == content:
                return None
            self._write(content)
            return "updated" if existed else "set"
        try:
            os.unlink(self.path)      # our own flag file
        except FileNotFoundError:
            return None
        return "cleared"

    def _write(self, content):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".usage-pause-", suffix=".tmp", dir=directory)
        try:
            os.fchmod(fd, 0o644)      # launchers (other processes of the same user) read it
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(content, f, sort_keys=True)
                f.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
