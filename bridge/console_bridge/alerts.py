"""Alert store and push-text filter (plan section 3 "Alert", section 6 "No alert storms").

An Alert is keyed by (server, kind, subject). The store keeps them in one JSON state file
(atomic writes, mode 0600) so the watcher and the app see the same list. Time is always passed
in as epoch seconds; nothing here reads the clock. Standard library only.

Besides the alerts, the file keeps a small push log per server (timestamps of recent pushes) so
the "6 pushes per 10 minutes" cap survives a restart.
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from typing import Dict, Iterator, List, Optional, Tuple

URGENT = "urgent"
NORMAL = "normal"
SEVERITIES = (URGENT, NORMAL)

RESOLVED_KEEP_S = 7 * 24 * 3600     # resolved alerts stay for the app's "recent" list
PUSH_LOG_KEEP_S = 3600              # push timestamps older than this are dropped

DEFAULT_STATE_PATH = "~/.local/state/agent-console/alerts.json"

Key = Tuple[str, str, str]


@dataclass
class Alert:
    server: str
    kind: str
    subject: str
    severity: str
    opened_at: float
    last_pushed_at: Optional[float] = None
    push_count: int = 0
    resolved_at: Optional[float] = None
    acknowledged_by: Optional[str] = None
    text: str = ""                       # one short line for the push (never pane contents)
    department: Optional[str] = None     # used only for grouping text
    resolution_note: Optional[str] = None  # e.g. "ran late" (quiet note when a missed job turns up)

    @property
    def key(self) -> Key:
        return (self.server, self.kind, self.subject)

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    def to_dict(self) -> dict:
        """The public form (API output): `text` with secret-looking words hidden (SR1 F8).
        The state file keeps the raw text (`state_dict`)."""
        from .prompt_parse import mask_secrets
        d = self.state_dict()
        d["text"] = mask_secrets(d.get("text") or "")[0]
        return d

    def state_dict(self) -> dict:
        d = asdict(self)
        d["key"] = list(self.key)
        return d

    @classmethod
    def from_dict(cls, raw: dict) -> "Alert":
        return cls(
            server=str(raw["server"]), kind=str(raw["kind"]), subject=str(raw["subject"]),
            severity=raw.get("severity") if raw.get("severity") in SEVERITIES else NORMAL,
            opened_at=float(raw["opened_at"]),
            last_pushed_at=_opt_float(raw.get("last_pushed_at")),
            push_count=int(raw.get("push_count") or 0),
            resolved_at=_opt_float(raw.get("resolved_at")),
            acknowledged_by=raw.get("acknowledged_by"),
            text=str(raw.get("text") or ""),
            department=raw.get("department"),
            resolution_note=raw.get("resolution_note"),
        )


def _opt_float(v):
    return None if v is None else float(v)


# Secret filter lives in secret_filter.py; re-exported here for existing callers.
from .secret_filter import MAX_PUSH_TEXT, filter_push_text, looks_secret  # noqa: E402,F401  (looks_secret: normal strength; pass strict=True for push text)


# ------------------------------------------------------------------ store
class AlertStore:
    def __init__(self, path: str = DEFAULT_STATE_PATH, quarantine: bool = True):
        """`quarantine=False` is for read-only users (the journal): a bad file is left in place."""
        self.path = os.path.expanduser(path)
        self._quarantine = quarantine
        self._alerts: Dict[Key, Alert] = {}
        self._push_log: Dict[str, List[float]] = {}
        self._batch = 0
        self._dirty = False
        self.load_problem: Optional[str] = None
        self._load()

    # -- persistence
    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("state file must hold an object")
            alerts = {}
            for raw in data.get("alerts", []):
                a = Alert.from_dict(raw)
                alerts[a.key] = a
            log = {}
            for server, stamps in (data.get("push_log") or {}).items():
                log[str(server)] = [float(t) for t in stamps]
            self._alerts, self._push_log = alerts, log
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            self.load_problem = "alerts state unreadable: %s" % e
            if self._quarantine:
                try:  # keep the bad file for a human; never delete
                    os.replace(self.path, self.path + ".bad")
                except OSError:
                    pass

    def save(self) -> None:
        data = {
            "version": 1,
            "alerts": [a.state_dict() for a in self._alerts.values()],
            "push_log": self._push_log,
        }
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".alerts-", suffix=".tmp", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)   # our own temp file
            except OSError:
                pass
            raise
        self._dirty = False

    def _changed(self) -> None:
        self._dirty = True
        if self._batch == 0:
            self.save()

    @contextmanager
    def batch(self) -> Iterator["AlertStore"]:
        """Group mutations into one write."""
        self._batch += 1
        try:
            yield self
        finally:
            self._batch -= 1
            if self._batch == 0 and self._dirty:
                self.save()

    # -- queries
    def get(self, key: Key) -> Optional[Alert]:
        return self._alerts.get(tuple(key))

    def all_alerts(self) -> List[Alert]:
        """Every alert held (open and recent resolved), oldest first."""
        return sorted(self._alerts.values(), key=lambda a: (a.opened_at, a.key))

    def open_alerts(self, server: Optional[str] = None, kind: Optional[str] = None) -> List[Alert]:
        return sorted((a for a in self._alerts.values()
                       if a.is_open and (server is None or a.server == server)
                       and (kind is None or a.kind == kind)),
                      key=lambda a: (a.opened_at, a.key))

    def recent(self, now: float) -> List[Alert]:
        """Resolved alerts from the last 7 days, newest first."""
        return sorted((a for a in self._alerts.values()
                       if a.resolved_at is not None and now - a.resolved_at <= RESOLVED_KEEP_S),
                      key=lambda a: -a.resolved_at)

    # -- changes
    def open(self, server: str, kind: str, subject: str, severity: str, now: float,
             text: str = "", department: Optional[str] = None) -> Tuple[Alert, bool]:
        """Open an alert, or return the one already open for the key. Returns (alert, created)."""
        if severity not in SEVERITIES:
            raise ValueError("severity must be urgent or normal")
        key = (server, kind, subject)
        existing = self._alerts.get(key)
        if existing is not None and existing.is_open:
            if text and text != existing.text:
                existing.text = text
                self._changed()
            return existing, False
        alert = Alert(server, kind, subject, severity, now, text=text, department=department)
        self._alerts[key] = alert    # a resolved record for the key is replaced by the new one
        self._changed()
        return alert, True

    def resolve(self, key: Key, now: float, note: Optional[str] = None) -> bool:
        """Condition cleared. Not pushed. False if there was no open alert."""
        a = self._alerts.get(tuple(key))
        if a is None or not a.is_open:
            return False
        a.resolved_at = now
        if note:
            a.resolution_note = note
        self._changed()
        return True

    def acknowledge(self, key: Key, by: str) -> bool:
        """Silences the reminder. False if there is no open alert for the key."""
        a = self._alerts.get(tuple(key))
        if a is None or not a.is_open:
            return False
        a.acknowledged_by = by
        self._changed()
        return True

    def mark_pushed(self, keys: List[Key], now: float) -> None:
        for k in keys:
            a = self._alerts.get(tuple(k))
            if a is not None:
                a.last_pushed_at = now
                a.push_count += 1
        self._changed()

    def record_push(self, server: str, now: float) -> None:
        log = [t for t in self._push_log.get(server, []) if now - t <= PUSH_LOG_KEEP_S]
        log.append(now)
        self._push_log[server] = log
        self._changed()

    def pushes_since(self, server: str, now: float, window_s: float) -> int:
        return sum(1 for t in self._push_log.get(server, []) if 0 <= now - t < window_s)

    def prune(self, now: float) -> int:
        """Drop resolved alerts older than 7 days. Returns how many were dropped."""
        old = [k for k, a in self._alerts.items()
               if a.resolved_at is not None and now - a.resolved_at > RESOLVED_KEEP_S]
        for k in old:
            del self._alerts[k]
        if old:
            self._changed()
        return len(old)
