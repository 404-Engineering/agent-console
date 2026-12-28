"""Claude transcript metadata (plan section 3, "Transcripts").

Reads `<root>/<project-dir>/<sessionId>.jsonl` for metadata only: session id,
cwd, entrypoint (`sdk-cli` is `claude -p`), first and last timestamp, and the
engineer id and brief parsed from the first user line. In-process sub-agents are
`<project-dir>/<sessionId>/subagents/agent-*.jsonl`. Only the head and tail of
each file are read, and results are cached by (size, mtime). No message text and
no account ids are ever returned. Standard library only.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .procinfo import parse_engineer_prompt

HEAD_MAX_LINES = 80
HEAD_MAX_BYTES = 2 * 1024 * 1024
TAIL_START = 64 * 1024
TAIL_MAX = 4 * 1024 * 1024
ENTRYPOINT_PRINT = "sdk-cli"


def parse_ts(value):
    """ISO timestamp (with Z or offset) to epoch seconds, else None."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass(frozen=True)
class SubagentMeta:
    agent_id: str
    parent_session_id: str
    first_ts: Optional[float]
    last_ts: Optional[float]


@dataclass
class SessionMeta:
    session_id: str
    project_dir: str
    cwd: Optional[str] = None
    entrypoint: Optional[str] = None
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    engineer_id: Optional[str] = None
    brief: Optional[str] = None
    subagents: List[SubagentMeta] = field(default_factory=list)

    @property
    def is_print(self):
        return self.entrypoint == ENTRYPOINT_PRINT


def _first_text(content):
    """The first text of a user message (str, or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                return block["text"]
            if isinstance(block, str):
                return block
    return None


def _read_head(path):
    """Yield parsed JSON objects from the first lines of the file."""
    used = 0
    with open(path, "rb") as fh:
        for i, raw in enumerate(fh):
            used += len(raw)
            if i >= HEAD_MAX_LINES or used > HEAD_MAX_BYTES:
                return
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _last_ts(path, size):
    """Timestamp of the last line that has one, reading from the end."""
    chunk = TAIL_START
    while True:
        start = max(0, size - chunk)
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(size - start)
        lines = data.split(b"\n")
        if start > 0:
            lines = lines[1:]  # first piece may be cut in half
        for raw in reversed(lines):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            ts = parse_ts(obj.get("timestamp")) if isinstance(obj, dict) else None
            if ts is not None:
                return ts
        if start == 0 or chunk >= TAIL_MAX:
            return None
        chunk *= 4


def read_session_file(path, project_dir=""):
    """Metadata of one top-level transcript, or None if it has no session id."""
    session_id = os.path.basename(path)[:-len(".jsonl")]
    meta = SessionMeta(session_id=session_id, project_dir=project_dir)
    size = os.path.getsize(path)
    prompt_seen = False
    for obj in _read_head(path):
        ts = parse_ts(obj.get("timestamp"))
        if ts is not None and (meta.first_ts is None or ts < meta.first_ts):
            meta.first_ts = ts
        if meta.cwd is None and isinstance(obj.get("cwd"), str):
            meta.cwd = obj["cwd"]
        if meta.entrypoint is None and isinstance(obj.get("entrypoint"), str):
            meta.entrypoint = obj["entrypoint"]
        if not prompt_seen:
            text = None
            if obj.get("type") == "user" and not obj.get("isSidechain"):
                msg = obj.get("message")
                text = _first_text(msg.get("content")) if isinstance(msg, dict) else None
            elif obj.get("type") == "queue-operation" and obj.get("operation") == "enqueue":
                text = obj.get("content") if isinstance(obj.get("content"), str) else None
            if text is not None:
                prompt_seen = True
                meta.engineer_id, meta.brief = parse_engineer_prompt(text)
        if prompt_seen and meta.cwd and meta.entrypoint:
            break
    meta.last_ts = _last_ts(path, size) if size else None
    if meta.last_ts is None:
        meta.last_ts = meta.first_ts
    return meta


def read_subagent_file(path, parent_session_id):
    agent_id = None
    first = None
    for obj in _read_head(path):
        if agent_id is None and isinstance(obj.get("agentId"), str):
            agent_id = obj["agentId"]
        ts = parse_ts(obj.get("timestamp"))
        if ts is not None and (first is None or ts < first):
            first = ts
        if agent_id and first is not None:
            break
    if agent_id is None:
        name = os.path.basename(path)[:-len(".jsonl")]
        agent_id = name[len("agent-"):] if name.startswith("agent-") else name
    size = os.path.getsize(path)
    last = _last_ts(path, size) if size else None
    return SubagentMeta(agent_id=agent_id, parent_session_id=parent_session_id,
                        first_ts=first, last_ts=last if last is not None else first)


class TranscriptIndex:
    """Scans a transcripts root; caches per-file results by (size, mtime_ns)."""

    def __init__(self, root):
        self.root = root
        self._cache: Dict[str, tuple] = {}
        self.read_count = 0   # files actually parsed (tests check the cache)

    def _cached(self, path, loader):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (st.st_size, st.st_mtime_ns)
        hit = self._cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        try:
            value = loader()
        except OSError:
            return None
        self.read_count += 1
        self._cache[path] = (key, value)
        return value

    def scan(self, modified_after=None):
        """All sessions (with their sub-agents). Files older than `modified_after`
        (epoch seconds, by mtime) are skipped without being opened."""
        out: List[SessionMeta] = []
        try:
            projects = sorted(os.listdir(self.root))
        except OSError:
            return out
        live_paths = set()
        for proj in projects:
            pdir = os.path.join(self.root, proj)
            if not os.path.isdir(pdir):
                continue
            try:
                names = sorted(os.listdir(pdir))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".jsonl"):
                    continue
                path = os.path.join(pdir, name)
                try:
                    mtime = os.stat(path).st_mtime
                except OSError:
                    continue
                subs = self._subagents(pdir, name[:-6], modified_after)
                if modified_after is not None and mtime < modified_after and not subs:
                    continue
                live_paths.add(path)
                meta = self._cached(path, lambda p=path, d=proj: read_session_file(p, d))
                if meta is None:
                    continue
                out.append(SessionMeta(**{**meta.__dict__, "subagents": subs}))
        return out

    def _subagents(self, pdir, session_id, modified_after):
        sdir = os.path.join(pdir, session_id, "subagents")
        try:
            names = sorted(os.listdir(sdir))
        except OSError:
            return []
        subs = []
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(sdir, name)
            try:
                if modified_after is not None and os.stat(path).st_mtime < modified_after:
                    continue
            except OSError:
                continue
            meta = self._cached(path, lambda p=path, s=session_id: read_subagent_file(p, s))
            if meta is not None:
                subs.append(meta)
        return subs
