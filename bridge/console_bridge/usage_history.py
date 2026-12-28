"""Usage history (U1): a 7-day record of usage readings and floor events.

Two JSON-lines files in the state folder, written by the watcher loop and read by
`GET /v1/usage/history`:

* `usage-history.jsonl`: one line per distinct reading,
  `{"t": taken_at, "five_hour_pct", "weekly_pct", "five_hour_resets_at", "weekly_resets_at"}`.
  A reading is appended only when its `taken_at` differs from the last one stored.
* `usage-events.jsonl`: transitions only,
  `{"t", "kind", "floor"|null, "five_hour_pct", "weekly_pct"}` with `kind` one of
  `floor_reached`, `floor_cleared` (per floor, from fresh readings) and `pause_set`,
  `pause_cleared` (when the watcher writes or removes the pause flag; `floor` is null).

On start the "previous state" is rebuilt from the files, so a restart invents no event.
Both files are trimmed to the last 7 days at most once an hour (tmp + rename). A missing,
corrupt or partial line never raises: it is skipped and counted. Times are epoch seconds,
always passed in.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from typing import Dict, List, Optional, Tuple

RETENTION_S = 7 * 24 * 3600
TRIM_EVERY_S = 3600
MAX_POINTS = 500
MIN_HOURS = 1
MAX_HOURS = 168
DEFAULT_HOURS = 24
FLOORS = ("weekly", "five_hour")
EVENT_KINDS = ("floor_reached", "floor_cleared", "pause_set", "pause_cleared")


def _num(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _pct_ok(v):
    return v is None or _num(v)


def _read_lines(path, valid) -> Tuple[List[dict], int]:
    """(records that pass `valid`, count of lines skipped). Never raises."""
    rows: List[dict] = []
    skipped = 0
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return rows, 0
    except OSError:
        return rows, 1
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            d = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            skipped += 1
            continue
        if isinstance(d, dict) and valid(d):
            rows.append(d)
        else:
            skipped += 1
    return rows, skipped


def _valid_reading(d):
    return _num(d.get("t")) and _pct_ok(d.get("five_hour_pct")) and _pct_ok(d.get("weekly_pct"))


def _valid_event(d):
    return (_num(d.get("t")) and d.get("kind") in EVENT_KINDS
            and (d.get("floor") is None or d.get("floor") in FLOORS)
            and _pct_ok(d.get("five_hour_pct")) and _pct_ok(d.get("weekly_pct")))


def downsample(readings: List[dict], start: float, end: float, max_points=MAX_POINTS) -> List[dict]:
    """At most `max_points` readings: the window is cut into equal buckets and the last
    reading of each bucket is kept. Input must be sorted by time."""
    if len(readings) <= max_points:
        return readings
    width = (end - start) / max_points
    if width <= 0:
        return readings[-max_points:]
    last: Dict[int, dict] = {}
    for r in readings:
        i = min(max_points - 1, max(0, int((r["t"] - start) // width)))
        last[i] = r
    return [last[i] for i in sorted(last)]


def read_history(history_path, events_path, now, hours=DEFAULT_HOURS):
    """The body of `GET /v1/usage/history` (without `generated_at`'s caller concerns)."""
    start = now - hours * 3600
    rows, skipped = _read_lines(history_path, _valid_reading)
    rows = sorted((r for r in rows if r["t"] >= start), key=lambda r: r["t"])
    evs, skipped_e = _read_lines(events_path, _valid_event)
    evs = sorted((e for e in evs if e["t"] >= start), key=lambda e: e["t"])
    readings = [{"t": r["t"], "five_hour_pct": r.get("five_hour_pct"), "weekly_pct": r.get("weekly_pct")}
                for r in downsample(rows, start, now)]
    events = [{"t": e["t"], "kind": e["kind"], "floor": e.get("floor"),
               "five_hour_pct": e.get("five_hour_pct"), "weekly_pct": e.get("weekly_pct")}
              for e in evs]
    return {"generated_at": now, "hours": hours, "readings": readings, "events": events,
            "skipped_lines": skipped + skipped_e}


class UsageHistory:
    """Records readings and floor events. `record()` is called by the watcher on each tick."""

    def __init__(self, history_path, events_path, retention_s=RETENTION_S, trim_every_s=TRIM_EVERY_S):
        self.history_path = os.path.expanduser(history_path)
        self.events_path = os.path.expanduser(events_path)
        self.retention_s = retention_s
        self.trim_every_s = trim_every_s
        self.skipped_lines = 0
        self._lock = threading.Lock()
        self._last_trim: Optional[float] = None
        self._last_t: Optional[float] = None
        self._floor_state: Dict[str, bool] = {f: False for f in FLOORS}
        self._paused = False
        self._rebuild()

    # ------------------------------------------------------------ state
    def _rebuild(self):
        rows, s1 = _read_lines(self.history_path, _valid_reading)
        evs, s2 = _read_lines(self.events_path, _valid_event)
        self.skipped_lines = s1 + s2
        if rows:
            self._last_t = rows[-1]["t"]       # file order: lines are appended in time order
        for e in evs:
            if e["kind"] == "floor_reached":
                self._floor_state[e["floor"]] = True
            elif e["kind"] == "floor_cleared":
                self._floor_state[e["floor"]] = False
            elif e["kind"] == "pause_set":
                self._paused = True
            elif e["kind"] == "pause_cleared":
                self._paused = False

    # ------------------------------------------------------------ writing
    def _append(self, path, record):
        line = json.dumps(record, sort_keys=True) + "\n"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        prefix = ""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                if f.tell() > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        prefix = "\n"       # a partial last line: do not glue onto it
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(prefix + line)

    def _event(self, now, kind, floor, reading):
        self._append(self.events_path, {
            "t": now, "kind": kind, "floor": floor,
            "five_hour_pct": reading.five_hour_pct if reading is not None else None,
            "weekly_pct": reading.weekly_pct if reading is not None else None})

    def record(self, status, now, pause_change=None):
        """Record one watcher pass. `status` is a readers.usage.UsageStatus (or None);
        `pause_change` is what PauseFlag.apply returned ("set", "cleared", "updated", None).
        Never raises: a file that cannot be written is skipped."""
        try:
            with self._lock:
                self._record(status, now, pause_change)
        except OSError:
            pass

    def _record(self, status, now, pause_change):
        reading = getattr(status, "reading", None)
        if reading is not None and reading.taken_at != self._last_t:
            self._append(self.history_path, {
                "t": reading.taken_at, "five_hour_pct": reading.five_hour_pct,
                "weekly_pct": reading.weekly_pct,
                "five_hour_resets_at": reading.five_hour_resets_at,
                "weekly_resets_at": reading.weekly_resets_at})
            self._last_t = reading.taken_at
        if reading is not None and status.state == "ok":
            for floor in FLOORS:
                at = floor in status.at_floor
                if at != self._floor_state[floor]:
                    self._event(now, "floor_reached" if at else "floor_cleared", floor, reading)
                    self._floor_state[floor] = at
        if pause_change == "set" and not self._paused:
            self._event(now, "pause_set", None, reading)
            self._paused = True
        elif pause_change == "cleared" and self._paused:
            self._event(now, "pause_cleared", None, reading)
            self._paused = False
        self._maybe_trim(now)

    # ------------------------------------------------------------ retention
    def _maybe_trim(self, now):
        if self._last_trim is not None and now - self._last_trim < self.trim_every_s:
            return
        self._last_trim = now
        cutoff = now - self.retention_s
        for path, valid in ((self.history_path, _valid_reading), (self.events_path, _valid_event)):
            self._trim(path, valid, cutoff)

    def _trim(self, path, valid, cutoff):
        rows, _ = _read_lines(path, valid)
        if not os.path.exists(path):
            return
        keep = [r for r in rows if r["t"] >= cutoff]
        directory = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(prefix=".usage-trim-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for r in keep:
                    f.write(json.dumps(r, sort_keys=True) + "\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------ reading
    def read(self, now, hours=DEFAULT_HOURS):
        return read_history(self.history_path, self.events_path, now, hours)
