"""Process table from `ps` and the `claude -p` engineer chain (plan section 3).

`ps -eo pid,ppid,lstart,args` text goes in (a thin function runs it, read-only).
The table keeps only what the graph needs: pid, ppid, start time, whether the
process is a `claude` process, and for `claude -p` engineers the engineer id,
brief name and model. The rest of the command line (the prompt) is never kept.
Standard library only.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterable, List, Optional

PS_COMMAND = ("ps", "-eo", "pid,ppid,lstart,args", "-ww")

_ENGINEER_RE = re.compile(r"You are engineer ([A-Za-z0-9][A-Za-z0-9_-]*)\s*\.")
_BRIEF_RE = re.compile(r"briefs/([A-Za-z0-9][A-Za-z0-9._-]*?)\.md")
_MODEL_RE = re.compile(r"(?:^|\s)--model[ =]([A-Za-z0-9._:-]+)")
_PROMPT_WINDOW = 600  # only this many characters after "You are engineer" are looked at


def parse_engineer_prompt(text):
    """Return (engineer_id, brief) from `You are engineer X. Read briefs/Y.md ...`.

    Either part may be None. The brief is the first one named that is not a
    shared "common" rules file. Nothing else from `text` is returned.
    """
    if not isinstance(text, str):
        return None, None
    m = _ENGINEER_RE.search(text)
    if not m:
        return None, None
    window = text[m.end():m.end() + _PROMPT_WINDOW]
    briefs = _BRIEF_RE.findall(window)
    brief = None
    for b in briefs:
        if not b.endswith("-common"):
            brief = b
            break
    if brief is None and briefs:
        brief = briefs[0]
    return m.group(1), brief


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    started: Optional[float]          # epoch seconds
    comm: str                         # basename of argv[0]
    is_claude: bool = False
    is_print: bool = False            # `claude -p` / `--print`
    engineer_id: Optional[str] = None
    brief: Optional[str] = None
    model: Optional[str] = None


def _parse_lstart(tokens, tz=None):
    try:
        dt = datetime.strptime(" ".join(tokens), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return dt.astimezone(tz).timestamp() if tz else dt.astimezone().timestamp()


def _is_print(tokens):
    for tok in tokens[1:8]:
        if tok in ("-p", "--print"):
            return True
    return False


def parse_ps(text, tz=None):
    """Parse `ps -eo pid,ppid,lstart,args` output. Returns {pid: Proc}.

    `lstart` is local time unless `tz` (a tzinfo) says otherwise. Lines that do
    not parse (including the header) are skipped.
    """
    table: Dict[int, Proc] = {}
    for line in (text or "").splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        args = parts[7] if len(parts) > 7 else ""
        started = _parse_lstart(parts[2:7], tz)
        pid, ppid = int(parts[0]), int(parts[1])
        tokens = args.split(None, 9)
        comm = os.path.basename(tokens[0]) if tokens else ""
        is_claude = comm == "claude"
        is_print = is_claude and _is_print(tokens)
        engineer_id = brief = model = None
        if is_print:
            engineer_id, brief = parse_engineer_prompt(args)
            found = _MODEL_RE.findall(args)
            model = found[-1] if found else None
        table[pid] = Proc(pid=pid, ppid=ppid, started=started, comm=comm, is_claude=is_claude,
                          is_print=is_print, engineer_id=engineer_id, brief=brief, model=model)
    return table


def run_ps(runner=None, timeout=10.0):
    """Run `ps` (read-only) and return its stdout text ('' on failure)."""
    run = runner or subprocess.run
    env = dict(os.environ, LC_ALL="C")
    try:
        done = run(list(PS_COMMAND), capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if getattr(done, "returncode", 1) == 0 else ""


def pane_pid_map(process_infos):
    """Map pid -> (terminal_id, role) from herdr `pane.process_info` results.

    `process_infos` is {terminal_id: process_info dict}. role is "foreground"
    for foreground processes and "shell" for the pane's shell pid.
    """
    out: Dict[int, tuple] = {}
    for terminal_id, info in (process_infos or {}).items():
        if not isinstance(info, dict):
            continue
        for p in info.get("foreground_processes") or []:
            if isinstance(p, dict) and isinstance(p.get("pid"), int):
                out[p["pid"]] = (terminal_id, "foreground")
        shell = info.get("shell_pid")
        if isinstance(shell, int) and shell not in out:
            out[shell] = (terminal_id, "shell")
    return out


@dataclass(frozen=True)
class LiveEngineer:
    pid: int
    started: Optional[float]
    engineer_id: Optional[str]
    brief: Optional[str]
    model: Optional[str]
    parent_pid: Optional[int] = None          # nearest `claude` ancestor
    parent_engineer_pid: Optional[int] = None  # set when that ancestor is itself a `claude -p`
    terminal_id: Optional[str] = None          # herdr pane the chain ended in
    chain: tuple = ()                          # pids from the engineer up to the pane process


def find_engineers(table, pane_pids=None, max_depth=12):
    """Find live `claude -p` engineers and link each to the pane that started it.

    Walk up the ppid chain; the first ancestor whose pid is a pane's foreground
    process (or, failing that, its shell) gives `terminal_id`. A `claude -p`
    that has a `claude -p` ancestor is a child of that engineer.
    """
    pane_pids = pane_pids or {}
    result: List[LiveEngineer] = []
    for proc in table.values():
        if not proc.is_print:
            continue
        chain = [proc.pid]
        parent_pid = None
        parent_eng = None
        terminal = None
        shell_terminal = None
        cur = proc
        seen = {proc.pid}
        for _ in range(max_depth):
            nxt = table.get(cur.ppid)
            if nxt is None or nxt.pid in seen or nxt.pid <= 1:
                break
            seen.add(nxt.pid)
            chain.append(nxt.pid)
            cur = nxt
            if nxt.is_claude and parent_pid is None:
                parent_pid = nxt.pid
                if nxt.is_print:
                    parent_eng = nxt.pid
            hit = pane_pids.get(nxt.pid)
            if hit:
                if hit[1] == "foreground":
                    terminal = hit[0]
                    break
                if shell_terminal is None:
                    shell_terminal = hit[0]
                    break
        if terminal is None:
            terminal = shell_terminal
        result.append(LiveEngineer(
            pid=proc.pid, started=proc.started, engineer_id=proc.engineer_id,
            brief=proc.brief, model=proc.model, parent_pid=parent_pid,
            parent_engineer_pid=parent_eng, terminal_id=terminal, chain=tuple(chain)))
    result.sort(key=lambda e: (e.started or 0, e.pid))
    return result
