"""Parse `agents/<dept>/notes/spawns.jsonl` (plan section 3, SpawnRecord; decision 14.19).

Start lines carry ts, machine, parent, parent_session, child_kind, child_id,
brief, report, model, pid, job. An `{"event":"exit","child_id":...,"code":N}`
line closes the latest open start with that child_id. Only those fields are
kept (anything else, such as prompt text, is dropped). Malformed lines are
skipped and counted. Standard library only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import List, Optional

from .transcripts import parse_ts

_STR_FIELDS = ("machine", "parent", "parent_session", "child_kind", "child_id",
               "brief", "report", "model", "job")
_MAX_STR = 200


@dataclass
class SpawnRecord:
    child_id: str
    ts: float
    machine: Optional[str] = None
    parent: Optional[str] = None
    parent_session: Optional[str] = None
    child_kind: Optional[str] = None
    brief: Optional[str] = None
    report: Optional[str] = None
    model: Optional[str] = None
    pid: Optional[int] = None
    job: Optional[str] = None
    department_id: Optional[str] = None
    exited: bool = False
    exit_code: Optional[int] = None
    exit_ts: Optional[float] = None


@dataclass
class SpawnSet:
    records: List[SpawnRecord]
    malformed: int = 0
    orphan_exits: int = 0


def _clean_str(value):
    if isinstance(value, str) and value.strip():
        return value.strip()[:_MAX_STR]
    return None


def parse_spawns(text, department_id=None):
    """Parse the file's text into a SpawnSet (records in file order)."""
    records: List[SpawnRecord] = []
    malformed = orphans = 0
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue
        child_id = _clean_str(obj.get("child_id"))
        if child_id is None:
            malformed += 1
            continue
        if obj.get("event") == "exit":
            code = obj.get("code")
            if isinstance(code, bool) or not (code is None or isinstance(code, int)):
                malformed += 1
                continue
            target = None
            for rec in reversed(records):
                if rec.child_id == child_id and not rec.exited:
                    target = rec
                    break
            if target is None:
                orphans += 1
                continue
            target.exited = True
            target.exit_code = code
            target.exit_ts = parse_ts(obj.get("ts"))
            continue
        if "event" in obj:
            malformed += 1
            continue
        ts = parse_ts(obj.get("ts"))
        if ts is None:
            malformed += 1
            continue
        pid = obj.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            pid = None
        fields = {k: _clean_str(obj.get(k)) for k in _STR_FIELDS if k != "child_id"}
        records.append(SpawnRecord(child_id=child_id, ts=ts, pid=pid,
                                   department_id=department_id, **fields))
    return SpawnSet(records=records, malformed=malformed, orphan_exits=orphans)


def load_spawns(path, department_id=None):
    """Read a spawns.jsonl file; a missing or unreadable file is an empty set."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return SpawnSet(records=[])
    return parse_spawns(text, department_id)
