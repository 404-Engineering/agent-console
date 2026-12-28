"""Derived session state (plan section 3, "Derived state, in priority order").

Pure functions. Time is always a parameter; nothing here calls time.time().
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

GONE = "gone"
BLOCKED_APPROVAL = "blocked_approval"
WAITING = "waiting"
STALLED = "stalled"
WORKING = "working"
DONE = "done"
IDLE = "idle"

# Priority order, first match wins.
PRIORITY = (GONE, BLOCKED_APPROVAL, WAITING, STALLED, WORKING, DONE, IDLE)

DEFAULT_STALL_LIMIT_S = 20 * 60

PERMISSION = "permission"
QUESTION = "question"


@dataclass(frozen=True)
class StateInput:
    herdr_status: str
    now: float
    exited: bool = False                     # pane.exited / pane.closed seen, or vanished
    is_agent: bool = False                   # pane has (or had) an agent
    prompt_kind: Optional[str] = None        # PERMISSION, QUESTION or None (unparsed)
    open_waiting_item: bool = False          # an open WaitingItem names this session/department
    idle_question_shaped: bool = False       # idle, detection buffer ends in a question
    last_output_at: Optional[float] = None   # when `revision` last changed
    stall_limit_s: float = DEFAULT_STALL_LIMIT_S


@dataclass(frozen=True)
class Derived:
    state: str
    may_be_waiting: bool = False   # the heuristic case: shown as "may be waiting"
    rule: int = 7                  # which rule (1..7) matched


def derive_state(inp: StateInput) -> Derived:
    status = inp.herdr_status

    # 1. gone
    if inp.exited or (inp.is_agent and status == "unknown"):
        return Derived(GONE, rule=1)

    # 2. blocked, needs approval
    if status == "blocked" and inp.prompt_kind == PERMISSION:
        return Derived(BLOCKED_APPROVAL, rule=2)

    # 3. waiting on you
    if status == "blocked":            # a question, or a prompt we could not parse
        return Derived(WAITING, rule=3)
    if inp.open_waiting_item:
        return Derived(WAITING, rule=3)
    if status == "idle" and inp.idle_question_shaped:
        return Derived(WAITING, may_be_waiting=True, rule=3)

    # 4. stalled
    if (status == "working" and inp.last_output_at is not None
            and inp.now - inp.last_output_at > inp.stall_limit_s):
        return Derived(STALLED, rule=4)

    # 5. working
    if status == "working":
        return Derived(WORKING, rule=5)

    # 6. done
    if status == "done":
        return Derived(DONE, rule=6)

    # 7. idle (everything else, including a plain shell reporting unknown)
    return Derived(IDLE, rule=7)


def find_duplicates(sessions: Iterable[Tuple[Tuple[str, str], Optional[str], bool]]) -> Set[Tuple[str, str]]:
    """Return the keys that share an agent_session with another *live* pane.

    ``sessions``: (key, agent_session, live) triples. The agent_session is the
    Claude session UUID; the same UUID in two live panes (on any server) is a
    duplicate. Panes without an agent_session never match.
    """
    by_session: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for key, agent_session, live in sessions:
        if live and agent_session:
            by_session[agent_session].append(key)
    out: Set[Tuple[str, str]] = set()
    for keys in by_session.values():
        if len(keys) > 1:
            out.update(keys)
    return out


@dataclass(frozen=True)
class Staleness:
    stale: bool
    age_s: Optional[float]


def staleness(reachable: bool, last_seen: Optional[float], now: float) -> Staleness:
    """stale = the bridge/server is unreachable; age is how old the last good read is."""
    if reachable:
        return Staleness(False, 0.0 if last_seen is not None else None)
    if last_seen is None:
        return Staleness(True, None)
    return Staleness(True, max(0.0, now - last_seen))


def worst_state(states: Iterable[str]) -> str:
    """Department roll-up: the state earliest in PRIORITY wins (idle if none)."""
    best = IDLE
    for s in states:
        if s in PRIORITY and PRIORITY.index(s) < PRIORITY.index(best):
            best = s
    return best
