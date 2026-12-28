"""Control endpoints, bridge half (C1; plan sections 4 "Typing"/"Approving" and 8).

Everything that can put input into a herdr pane goes through `Controller`:

  * **Tiers are decided here**, from a fresh read of the target pane, never from the request:
      1  composer text to an idle agent pane (`agent.prompt`; herdr refuses it if blocked)
      2  approving a prompt, or any key, to an agent pane
      3  any text or key to a plain shell pane (no agent in it)
      3T anything into a sensitive department's workspace (mapping `sensitive: true`), any pane
    A pane that is unknown, gone, or in no department is refused.
  * **Two-step for 2, 3, 3T:** the request returns a pending action `{id, hash, tier,
    expires_at}`; `confirm {id, hash, typed_name?}` must come from the same vpn node,
    within 60 s, once, with the matching hash and (3/3T) the typed name. 3T confirms are
    refused before 5 s. Pendings live only in memory; ids are random and compared in constant
    time. Any confirm attempt from the owning node uses the pending up, right or wrong.
    `POST /v1/pending/<id>/cancel {hash}` (PC1) drops a pending under the same node/expiry/hash
    rules; it only removes (audit line first), and a wrong hash leaves the pending alone.
  * **Compare-and-send:** right before sending (Tier 1 too) the pane is read again; if its
    status, agent, place or tier changed, or (approvals) the prompt hash changed, nothing is
    sent. An unparseable prompt can't be approved.
  * **Secret text** (shared filter) is refused before anything else; the audit keeps the cut text.
  * **Rate limits:** 30 inputs and 3 approvals per minute per device.
  * **A blocked agent takes only Esc / Ctrl+C as keys** (SR1 F2): any other allowed key (a
    digit, Enter, an arrow, Tab) could answer the prompt on screen, which is an approval and
    must go through `POST /v1/approve` (prompt hash bound, compare-and-send, 3 a minute). Such
    keys are refused (409 `use_approve`) at the request and again at the confirm.
  * **Intervals use the monotonic clock** (SR1 F10): pending expiry, the 3T 5 s wait and the
    rate limits. The wall clock is used only for display (`created_at`, `expires_at`,
    `last_sent.at`) and audit timestamps.
  * **Audit first:** every request, pending, confirm, send, refusal and expiry writes its line
    before acting; if the write fails, nothing is sent (503).
  * After a 3T send, a `sensitive_action` push goes through the notifier (filtered text).

Only this module constructs `herdr_input.HerdrInputClient`. Routes are registered by
`install(runtime)` (called from app.py); the WebSocket stays read-only.

Lifecycle (C3, `lifecycle.py`): start/stop pendings (`LIFECYCLE_ACTIONS`) live in the same
pending table and are confirmed through the same `POST /v1/confirm` with the same rules (node,
60 s, once, hash, typed name, 3T wait). After those checks the confirm is handed to the attached
lifecycle handler, which re-checks its guards under the lock and returns a `Deferred` so a recipe
(up to its timeout) runs outside the controller lock. The only input lifecycle can send is the
fixed `/exit` prompt (`send_exit`).
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import auth
from . import prompt_parse
from .audit import AuditError
from .herdr_client import HerdrConnectionError, HerdrError
from .herdr_input import (CONSTRUCT_KEY, KEY_ALLOW_LIST, HerdrInputClient, InputRefused,
                          check_keys, check_text)
from .model import Session
from .readers import departments as dept_mod
from .secret_filter import filter_push_text, looks_secret

PENDING_TTL_S = 60.0
SENSITIVE_MIN_WAIT_S = 5.0
INPUTS_PER_MIN = 30
APPROVALS_PER_MIN = 3
RATE_WINDOW_S = 60.0
MAX_PENDING_PER_DEVICE = 10
CONTROL_MAX_BODY = 32 * 1024          # bytes; text is at most 4000 characters
AUDIT_TEXT_MAX = 4000

T1, T2, T3, T3T = "1", "2", "3", "3T"
TEXT, KEYS, APPROVE = "text", "keys", "approve"

# C3 lifecycle actions (confirmed here, executed by lifecycle.py)
SESSION_START, SESSION_STOP = "session_start", "session_stop"
DEPARTMENT_START, DEPARTMENT_STOP = "department_start", "department_stop"
LIFECYCLE_ACTIONS = frozenset({SESSION_START, SESSION_STOP, DEPARTMENT_START, DEPARTMENT_STOP})
EXIT_TEXT = "/exit"                   # the only text lifecycle sends: a graceful session stop

READY_STATUSES = ("idle", "done")     # an agent pane that may take composer text
# Keys a *blocked* agent may get on /v1/input/keys: they dismiss or interrupt, never approve.
BLOCKED_SAFE_KEYS = frozenset({"esc", "ctrl+c"})

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_TERMINAL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_OPTION_RE = re.compile(r"^[0-9]$")
_PENDING_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # secrets.token_urlsafe(24): 32 chars


# ---------------------------------------------------------------- the pane, as read from herdr
@dataclasses.dataclass(frozen=True)
class PaneView:
    terminal_id: str
    pane_id: str
    workspace_id: str
    workspace_label: str
    agent: Optional[str]
    herdr_status: str
    cwd: Optional[str]
    foreground_cwd: Optional[str]
    prompt: Optional[prompt_parse.PromptCard] = None   # approvals only (detection read)
    screen_read: bool = False

    def fingerprint(self):
        """What must not change between the pending and the send."""
        return (self.pane_id, self.workspace_id, self.workspace_label, self.agent or "",
                self.herdr_status)


def view_from_snapshot(snap: Dict[str, Any], terminal_id: str) -> Optional[PaneView]:
    """The pane with this terminal id in a herdr `session.snapshot`, or None."""
    pane = next((p for p in snap.get("panes", []) if p.get("terminal_id") == terminal_id), None)
    if pane is None:
        return None
    agent = next((a for a in snap.get("agents", []) if a.get("terminal_id") == terminal_id), None)
    s = Session.from_herdr("", pane, agent)
    labels = {w.get("workspace_id"): w.get("label") or "" for w in snap.get("workspaces", [])}
    return PaneView(terminal_id=terminal_id, pane_id=s.pane_id, workspace_id=s.workspace_id,
                    workspace_label=labels.get(s.workspace_id, ""), agent=s.agent or None,
                    herdr_status=s.herdr_status or "unknown", cwd=s.cwd,
                    foreground_cwd=s.foreground_cwd)


# ---------------------------------------------------------------- the tier decision (pure)
@dataclasses.dataclass(frozen=True)
class TierDecision:
    allowed: bool
    tier: Optional[str] = None
    code: Optional[str] = None          # refusal code
    message: Optional[str] = None
    department_id: Optional[str] = None
    sensitive: bool = False
    is_agent: bool = False
    typed_name: Optional[str] = None    # what must be typed to confirm (3 and 3T)


def _refuse(code, message):
    return TierDecision(False, code=code, message=message)


def _dept_by_cwd(departments, path):
    return dept_mod.match_department(departments, None, path) if path else None


def decide_tier(action: str, view: Optional[PaneView], departments, keys=None) -> TierDecision:
    """Decide the tier of `action` on the pane `view`. Never looks at the request's claims.

    `keys` (KEYS only): the exact keys to send. While the agent is blocked, any key other than
    Esc / Ctrl+C is refused (`use_approve`). Callers that only want the pane's placement leave
    it None (nothing is sent on that decision)."""
    if view is None:
        return _refuse("unknown_pane", "no such pane on this server")
    depts = list(departments or [])
    by_id = {d.id: d for d in depts}
    dept_id = dept_mod.match_department(depts, view.workspace_label or None, view.cwd)
    if dept_id is None:
        return _refuse("unknown_department", "the pane belongs to no department")
    # Sensitive wins if ANY way of placing the pane points at a sensitive department.
    candidates = [dept_mod.match_department(depts, view.workspace_label or None, None),
                  _dept_by_cwd(depts, view.cwd), _dept_by_cwd(depts, view.foreground_cwd), dept_id]
    sensitive_dept = next((by_id[c] for c in candidates if c and by_id[c].sensitive), None)
    dept = sensitive_dept or by_id[dept_id]
    is_agent = bool(view.agent)
    status = view.herdr_status

    if action == TEXT:
        if is_agent:
            if status == "blocked":
                return _refuse("agent_blocked", "the agent is waiting on a prompt; answer it first")
            if status not in READY_STATUSES:
                return _refuse("agent_busy", "the agent is not idle (%s)" % status)
            base = T1
        else:
            base = T3
    elif action == KEYS:
        if is_agent and status == "blocked" and keys is not None and \
                any(k not in BLOCKED_SAFE_KEYS for k in keys):
            return _refuse("use_approve", "the agent is showing a prompt: answer it with "
                           "POST /v1/approve (only Esc and Ctrl+C are sent as keys while blocked)")
        base = T2 if is_agent else T3
    elif action == APPROVE:
        if not is_agent:
            return _refuse("not_agent", "only an agent's prompt can be approved")
        if status != "blocked":
            return _refuse("not_blocked", "the agent is not showing a prompt")
        base = T2
    else:
        return _refuse("bad_request", "unknown action")

    tier = T3T if sensitive_dept is not None else base
    typed = None
    if tier in (T3, T3T):
        typed = dept.name if is_agent else (view.workspace_label or None)
        if not typed:
            return _refuse("no_label", "a shell pane needs a workspace label to confirm against")
    return TierDecision(True, tier=tier, department_id=dept.id, sensitive=sensitive_dept is not None,
                        is_agent=is_agent, typed_name=typed)


def action_hash(action, server_id, terminal_id, payload, prompt_hash=None):
    """SHA-256 of action, server, terminal id, the exact text/keys/option and the prompt hash."""
    raw = json.dumps([action, server_id, terminal_id, payload, prompt_hash or ""],
                     separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _typed_ok(typed, expected, extra=()):
    if not isinstance(typed, str) or not expected:
        return False
    t = typed.strip().casefold()
    return any(t == e.strip().casefold() for e in (expected,) + tuple(extra) if e)


def cut_text(text):
    """Secret-cut text for audit lines and `last_sent`."""
    if text is None:
        return None
    masked, _ = prompt_parse.mask_secrets(str(text)[:AUDIT_TEXT_MAX])
    return masked


# ---------------------------------------------------------------- pending actions and limits
@dataclasses.dataclass
class Pending:
    id: str
    hash: str
    tier: str
    action: str
    terminal_id: str
    payload: Any                 # text (str), keys (list) or option (str)
    prompt_hash: Optional[str]
    prompt_text: Optional[str]   # secret-cut, for the audit and the sheet
    node: str
    device: str
    user: str
    created: float
    expires: float
    typed_name: Optional[str]
    department_id: Optional[str]
    workspace_label: str
    fingerprint: tuple
    kind: str = "input"          # "input" (C1) or "lifecycle" (C3)
    t0: Optional[float] = None   # monotonic time of creation (intervals); None: use `created`

    def age(self, mono_now):
        """Seconds since creation on the monotonic clock."""
        return mono_now - (self.created if self.t0 is None else self.t0)

    def expired(self, mono_now):
        return self.age(mono_now) > PENDING_TTL_S

    def public(self, server_id):
        d = {"id": self.id, "hash": self.hash, "tier": self.tier, "action": self.action,
             "server_id": server_id, "terminal_id": self.terminal_id,
             "created_at": self.created, "expires_at": self.expires,
             "typed_name_required": self.tier in (T3, T3T),
             "confirm_not_before": self.created + (SENSITIVE_MIN_WAIT_S if self.tier == T3T else 0.0),
             "department_id": self.department_id, "workspace_label": self.workspace_label}
        if self.action in LIFECYCLE_ACTIONS:
            d.update(lifecycle_fields(self.payload, mask=True))
        elif self.action == TEXT:
            d["text"] = cut_text(self.payload)
        elif self.action == KEYS:
            d["keys"] = list(self.payload)
        else:
            d["option"] = self.payload
            d["prompt_text"] = self.prompt_text
            d["prompt_hash"] = self.prompt_hash
        return d


class RateLimiter:
    def __init__(self, limit, window_s=RATE_WINDOW_S):
        self.limit, self.window = limit, window_s
        self._hits: Dict[str, collections.deque] = {}

    def allow(self, key, now):
        q = self._hits.setdefault(key, collections.deque())
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True

    def retry_after(self, key, now):
        """Whole seconds (at least 1) until the window lets `key`'s next request in: the
        oldest hit still in the window leaves it at `q[0] + window`. Read-only (CR1)."""
        q = self._hits.get(key)
        live = [t for t in (q or ()) if now - t < self.window]
        if len(live) < self.limit:
            return 1
        return max(1, int(math.ceil(live[-self.limit] + self.window - now)))


class Refusal(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(code)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


class AuditDown(Exception):
    """The audit line could not be written: act on nothing."""


class Deferred:
    """Returned by a lifecycle confirm: `run()` -> (status, body), called outside the lock."""

    def __init__(self, run):
        self.run = run


def mask_argv(argv):
    """Display copy of a lifecycle argv: secret-looking items masked (FX4).

    Each item goes through `prompt_parse.mask_secrets` (secret-looking words become
    `[hidden]`). An item that looks secret only together with the item before it
    (`--token` `abc...`, joined by a space or `=`) is replaced by `[hidden]` whole.
    For display only: the pending hash is computed on the raw argv, so confirm still matches.
    """
    out = []
    prev = None
    for a in argv:
        if not isinstance(a, str):
            out.append(a)
            prev = None
            continue
        if looks_secret(a):
            out.append(prompt_parse.mask_secrets(a)[0])
        elif prev is not None and not looks_secret(prev) and \
                (looks_secret(prev + " " + a) or looks_secret(prev + "=" + a)):
            out.append(prompt_parse.HIDDEN)
        else:
            out.append(a)
        prev = a
    return out


def argv_hash(argv):
    """SHA-256 hex of the RAW argv as run (G1): `json.dumps(list(argv), separators=(",", ":"),
    ensure_ascii=False)` encoded UTF-8, the same encoding as `action_hash`. Audit lines carry it
    next to the masked argv, so a line can still be matched to its recipe."""
    raw = json.dumps(list(argv), separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def lifecycle_fields(payload, mask=False, with_hash=False):
    """Audit/public fields of a lifecycle payload {"department", "argv"} or {"department", "text"}.

    `mask=True` masks secret-looking argv items: the pending answer, /v1/pending (FX4) and,
    with `with_hash=True`, every audit line (G1), which then also carries `argv_hash`, the
    hash of the raw argv. The command that runs is always the raw argv."""
    payload = payload if isinstance(payload, dict) else {}
    out = {"department_id": payload.get("department")}
    if "argv" in payload:
        argv = list(payload.get("argv") or [])
        out["argv"] = mask_argv(argv) if mask else argv
        if with_hash:
            out["argv_hash"] = argv_hash(argv)
    if "text" in payload:
        out["text"] = payload.get("text")
    return out


# ---------------------------------------------------------------- the controller
class Controller:
    def __init__(self, server_id: str, audit, reader, departments: Callable[[], list],
                 notifier=None, *, herdr_socket: str, clock: Callable[[], float] = time.time,
                 push_async: bool = True, audit_dir: Optional[str] = None,
                 input_timeout: float = 5.0, monotonic: Optional[Callable[[], float]] = None):
        """`clock`: wall clock, display and audit only. `monotonic`: every interval. Left None,
        it is `time.monotonic` when `clock` is the real wall clock, and `clock` itself when a test
        injects a fake clock (so one fake drives both)."""
        self.server_id = server_id
        self.audit = audit
        self.reader = reader                     # B2's read-only HerdrClient
        self.departments = departments
        self.notifier = notifier
        self.clock = clock
        self.mono = monotonic or (time.monotonic if clock is time.time else clock)
        self.push_async = push_async
        self._input = HerdrInputClient(herdr_socket, key=CONSTRUCT_KEY, timeout=input_timeout)
        self._lock = threading.RLock()
        self._pending: Dict[str, Pending] = {}
        self._inputs = RateLimiter(INPUTS_PER_MIN)
        self._approvals = RateLimiter(APPROVALS_PER_MIN)
        self._last_sent: Dict[str, Dict[str, Any]] = {}
        self._lifecycle = None                   # lifecycle.Lifecycle, attached by C3
        if audit_dir:
            self._last_sent.update(seed_last_sent(audit_dir))

    # ------------------------------------------------------------ audit helpers
    def _base(self, caller, action, terminal_id=None):
        return {"event": "control", "action": action, "server": self.server_id,
                "device": caller.device_name, "node": caller.node, "user": caller.user,
                "terminal_id": terminal_id, "department_id": None}

    def _write(self, rec):
        try:
            self.audit.append(rec)
        except (AuditError, OSError, Exception) as e:   # any failure: act on nothing
            sys.stderr.write("console-bridge: control audit write failed: %s\n" % type(e).__name__)
            raise AuditDown()

    def _refuse(self, base, status, code, message, extra=None, **fields):
        rec = dict(base, result="refused", code=code, **fields)
        self._write(rec)
        raise Refusal(status, code, message, extra)

    # ------------------------------------------------------------ reads
    def _observe(self, terminal_id, with_screen=False):
        try:
            snap = self.reader.snapshot()
        except (HerdrError, HerdrConnectionError, OSError) as e:
            raise Refusal(502, "herdr_unavailable", "herdr could not be read: %s" % type(e).__name__)
        view = view_from_snapshot(snap, terminal_id)
        if view is None or not with_screen:
            return view
        try:
            read = self.reader.pane_read(view.pane_id, "detection")
        except HerdrError:
            return None                              # the pane went away between the reads
        except (HerdrConnectionError, OSError) as e:
            raise Refusal(502, "herdr_unavailable", "herdr could not be read: %s" % type(e).__name__)
        card = prompt_parse.parse_prompt(read.get("text", "") or "")
        return dataclasses.replace(view, prompt=card, screen_read=True)

    # ------------------------------------------------------------ expiry
    def sweep(self, mono_now=None):
        """Drop expired pendings, one audit line each (written before the drop).
        `mono_now`: the monotonic clock (`self.mono()`), never the wall clock."""
        now = self.mono() if mono_now is None else mono_now
        with self._lock:
            for pid, p in list(self._pending.items()):
                if p.expired(now):
                    try:
                        self.audit.append({"event": "control", "action": "expire",
                                           "server": self.server_id, "device": p.device,
                                           "node": p.node, "user": p.user,
                                           "terminal_id": p.terminal_id, "tier": p.tier,
                                           "department_id": p.department_id,
                                           "pending_id": p.id, "pending_action": p.action,
                                           "workspace": p.workspace_label, "result": "expired"})
                    except Exception:
                        pass                         # dropping a pending is always safe
                    del self._pending[pid]

    # ------------------------------------------------------------ entry points (status, body)
    def request(self, caller, action, body, tier1_only=False, department=None):
        """`tier1_only`: refuse (409 `not_tier1`, no pending) if the tier comes out above 1.
        Used by callers that must never open a confirmation (C4's tell-the-session).
        `department`: if given, refuse (409 `other_department`, nothing sent) unless the pane's
        department, read fresh here, is exactly this id (SR1 F7: tell only the item's own dept)."""
        with self._lock:
            try:
                return self._request(caller, action, body, tier1_only, department)
            except Refusal as r:
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
            except AuditDown:
                return 503, {"error": "unavailable"}

    def confirm(self, caller, body):
        with self._lock:
            try:
                result = self._confirm(caller, body)
            except Refusal as r:
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
            except AuditDown:
                return 503, {"error": "unavailable"}
        if isinstance(result, Deferred):             # a lifecycle run, outside the lock
            try:
                return result.run()
            except Refusal as r:
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
            except AuditDown:
                return 503, {"error": "unavailable"}
        return result

    def cancel(self, caller, pending_id, body):
        """PC1: drop one of the caller's own pendings. Removes only: nothing is sent and the
        lifecycle handler is never called. Not an input (no rate limit)."""
        with self._lock:
            try:
                return self._cancel(caller, pending_id, body)
            except Refusal as r:
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
            except AuditDown:
                return 503, {"error": "unavailable"}

    # ------------------------------------------------------------ lifecycle hooks (C3)
    @property
    def lock(self):
        return self._lock

    def attach_lifecycle(self, handler):
        """`handler.confirmed(caller, pending, base, info)` runs lifecycle confirms."""
        self._lifecycle = handler

    def open_pending(self, caller, base, p, fields=None):
        """Store a lifecycle pending (call with the lock held). Audit line first."""
        if sum(1 for q in self._pending.values() if q.node == caller.node) >= MAX_PENDING_PER_DEVICE:
            self._refuse(base, 429, "too_many_pending", "too many open confirmations", **(fields or {}))
        self._write(dict(base, result="pending", tier=p.tier, pending_id=p.id,
                         **self._payload_fields(p.action, p.payload), **(fields or {})))
        self._pending[p.id] = p
        return 202, {"pending": p.public(self.server_id)}

    def observe(self, terminal_id):
        return self._observe(terminal_id)

    def send_exit(self, pane_id):
        """The graceful stop of one agent session: the fixed `/exit` prompt, nothing else."""
        return self._input.agent_prompt(pane_id, EXIT_TEXT)

    def pending_for(self, caller):
        with self._lock:
            now = self.clock()
            self.sweep(self.mono())
            mine = [p.public(self.server_id) for p in self._pending.values() if p.node == caller.node]
            mine.sort(key=lambda d: d["created_at"])
            return 200, {"generated_at": now, "pending": mine, "total": len(mine)}

    def last_sent(self, terminal_id):
        with self._lock:
            return self._last_sent.get(terminal_id)

    # ------------------------------------------------------------ request
    def _request(self, caller, action, body, tier1_only=False, department=None):
        now, mono = self.clock(), self.mono()        # wall: display; mono: intervals
        self.sweep(mono)
        terminal_id = body.get("terminal_id")
        tid = terminal_id if isinstance(terminal_id, str) and _TERMINAL_RE.match(terminal_id) else None
        base = self._base(caller, action, tid)
        text = body.get("text") if action == TEXT else None
        rec = dict(base, result="received")
        if action == TEXT:
            rec["text"] = cut_text(text) if isinstance(text, str) else None
        elif action == KEYS:
            rec["keys"] = [k for k in body.get("keys", []) if isinstance(k, str)][:8] \
                if isinstance(body.get("keys"), list) else None
        else:
            rec["option"] = body.get("option") if isinstance(body.get("option"), str) else None
        self._write(rec)                                      # 1. the request itself

        if tid is None:
            self._refuse(base, 400, "bad_request", "terminal_id is required")
        # 2. secret text: refused before anything else
        if action == TEXT and isinstance(text, str) and looks_secret(text):
            self._refuse(base, 422, "secret_text",
                         "the text looks like a secret (key, token); it is never sent from the app",
                         text=cut_text(text))
        # 3. shape
        payload, prompt_hash_in = None, None
        try:
            if action == TEXT:
                payload = check_text(text)
            elif action == KEYS:
                payload = check_keys(body.get("keys"))
            else:
                option = body.get("option")
                prompt_hash_in = body.get("prompt_hash")
                if not isinstance(option, str) or not _OPTION_RE.match(option):
                    raise InputRefused("option must be one digit")
                if not isinstance(prompt_hash_in, str) or not _HASH_RE.match(prompt_hash_in):
                    raise InputRefused("prompt_hash must be the card's SHA-256")
                payload = option
        except InputRefused as e:
            self._refuse(base, 400, "bad_request", str(e))
        # 4. rate limits (per device)
        dev = caller.device_name or caller.node
        if action == APPROVE and not self._approvals.allow(dev, mono):
            self._refuse(base, 429, "rate_limited", "at most %d approvals a minute" % APPROVALS_PER_MIN,
                         {"retry_after": self._approvals.retry_after(dev, mono)})
        if not self._inputs.allow(dev, mono):
            self._refuse(base, 429, "rate_limited", "at most %d inputs a minute" % INPUTS_PER_MIN,
                         {"retry_after": self._inputs.retry_after(dev, mono)})
        # 5. read the pane and decide the tier here
        view = self._observe(tid, with_screen=(action == APPROVE))
        depts = self.departments()
        decision = decide_tier(action, view, depts, keys=payload if action == KEYS else None)
        base = dict(base, department_id=decision.department_id or _place(depts, view))
        fields = self._view_fields(view)
        if not decision.allowed:
            status = 404 if decision.code == "unknown_pane" else 409
            self._refuse(base, status, decision.code, decision.message, **fields)
        prompt_hash, prompt_text = None, None
        if action == APPROVE:
            card = view.prompt
            if card is None or not card.options:
                self._refuse(base, 409, "unparseable_prompt",
                             "the prompt could not be read; open the terminal", tier=decision.tier, **fields)
            prompt_text = cut_text(card.text)
            if not hmac.compare_digest(card.prompt_hash, prompt_hash_in):
                self._refuse(base, 409, "prompt_changed", "the prompt changed",
                             extra={"prompt_card": prompt_parse.display_card(card.to_dict())},
                             tier=decision.tier, prompt_text=prompt_text, prompt_hash=card.prompt_hash,
                             **fields)
            if payload not in [o.get("key") for o in card.options]:
                self._refuse(base, 409, "unknown_option", "that option is not on the prompt",
                             tier=decision.tier, prompt_text=prompt_text, prompt_hash=card.prompt_hash,
                             **fields)
            prompt_hash = card.prompt_hash

        if department is not None and decision.department_id != department:
            self._refuse(base, 409, "other_department", "the pane is not in the expected "
                         "department; nothing was sent", tier=decision.tier, **fields)
        if tier1_only and decision.tier != T1:
            self._refuse(base, 409, "not_tier1", "this needs a confirmation (Tier %s); nothing was "
                         "sent" % decision.tier, tier=decision.tier, **fields)

        if decision.tier == T1:
            # compare-and-send for Tier 1: read again right before sending
            view2 = self._observe(tid)
            self._compare(base, action, view, view2, decision, None)
            return self._send(base, action, payload, view2, decision.tier, None, None, None,
                              caller)

        # Tier 2, 3, 3T: pending action
        mine = sum(1 for p in self._pending.values() if p.node == caller.node)
        if mine >= MAX_PENDING_PER_DEVICE:
            self._refuse(base, 429, "too_many_pending", "too many open confirmations", **fields)
        p = Pending(id=secrets.token_urlsafe(24),
                    hash=action_hash(action, self.server_id, tid, payload, prompt_hash),
                    tier=decision.tier, action=action, terminal_id=tid, payload=payload,
                    prompt_hash=prompt_hash, prompt_text=prompt_text, node=caller.node,
                    device=caller.device_name, user=caller.user, created=now,
                    expires=now + PENDING_TTL_S, typed_name=decision.typed_name,
                    department_id=decision.department_id,
                    workspace_label=view.workspace_label, fingerprint=view.fingerprint(), t0=mono)
        self._write(dict(base, result="pending", tier=p.tier, pending_id=p.id,
                         prompt_text=prompt_text, prompt_hash=prompt_hash,
                         **self._payload_fields(action, payload), **fields))   # before it exists
        self._pending[p.id] = p
        return 202, {"pending": p.public(self.server_id)}

    # ------------------------------------------------------------ confirm
    def _confirm(self, caller, body):
        mono = self.mono()
        self.sweep(mono)
        pid, h, typed = body.get("id"), body.get("hash"), body.get("typed_name")
        base = self._base(caller, "confirm")
        self._write(dict(base, result="received",
                         pending_id=pid if isinstance(pid, str) else None))
        if not isinstance(pid, str) or not isinstance(h, str) or \
                (typed is not None and not isinstance(typed, str)):
            self._refuse(base, 400, "bad_request", "id and hash are required strings")
        found = None
        for p in list(self._pending.values()):       # constant-time compare, no early exit
            if hmac.compare_digest(p.id.encode(), pid.encode()):
                found = p
        if found is None or found.node != caller.node:
            # another node's pending is not revealed and is not used up
            self._refuse(base, 404, "no_such_pending", "no such pending action",
                         pending_id=pid[:64])
        p = found
        del self._pending[p.id]                      # once: any attempt from its node uses it
        base = dict(base, terminal_id=p.terminal_id, pending_action=p.action,
                    department_id=p.department_id)
        info = dict(pending_id=p.id, tier=p.tier, workspace=p.workspace_label,
                    prompt_text=p.prompt_text, prompt_hash=p.prompt_hash,
                    **self._payload_fields(p.action, p.payload))
        if p.expired(mono):
            self._write(dict(base, result="expired", code="expired", **info))
            raise Refusal(410, "expired", "the confirmation window (60 s) has passed")
        if not hmac.compare_digest(p.hash.encode(), h.encode()):
            self._refuse(base, 409, "hash_mismatch", "the hash does not match the pending action", **info)
        if p.tier == T3T and p.age(mono) < SENSITIVE_MIN_WAIT_S:
            self._refuse(base, 409, "too_early", "sensitive actions wait 5 s before confirming", **info)
        if p.tier in (T3, T3T) and not _typed_ok(typed, p.typed_name):
            self._refuse(base, 409, "typed_name_wrong", "type the name shown to confirm", **info)
        if p.action in LIFECYCLE_ACTIONS:
            if self._lifecycle is None:
                self._refuse(base, 409, "unavailable", "lifecycle is not enabled", **info)
            return self._lifecycle.confirmed(caller, p, base, info)
        # compare-and-send
        view = self._observe(p.terminal_id, with_screen=(p.action == APPROVE))
        decision = decide_tier(p.action, view, self.departments(),
                               keys=p.payload if p.action == KEYS else None)
        if view is None:
            self._refuse(base, 409, "pane_gone", "the pane is gone", **info)
        if not decision.allowed or decision.tier != p.tier or view.fingerprint() != p.fingerprint:
            self._refuse(base, 409, "state_changed", "the pane changed since the request",
                         **dict(info, **self._view_fields(view)))
        if p.action == APPROVE:
            card = view.prompt
            if card is None or not hmac.compare_digest(card.prompt_hash, p.prompt_hash or ""):
                extra = {"prompt_card": prompt_parse.display_card(card.to_dict())} if card else {}
                self._refuse(base, 409, "prompt_changed", "the prompt changed", extra=extra, **info)
        return self._send(base, p.action, p.payload, view, p.tier, p.id, p.prompt_hash,
                          p.prompt_text, caller)

    # ------------------------------------------------------------ cancel (PC1)
    def _cancel(self, caller, pid, body):
        """Same node, not expired, matching hash (constant time); audit line, then removal.
        Unlike confirm, a wrong hash does NOT use the pending up: it stays until it expires."""
        mono = self.mono()
        ok_id = isinstance(pid, str) and _PENDING_ID_RE.match(pid) is not None
        base = self._base(caller, "cancel")
        self._write(dict(base, result="received", pending_id=pid if ok_id else None))
        h = body.get("hash")
        if not isinstance(h, str):
            self._refuse(base, 400, "bad_request", "hash is a required string",
                         pending_id=pid if ok_id else None)
        found = None
        if ok_id:
            for p in list(self._pending.values()):   # constant-time compare, no early exit
                if hmac.compare_digest(p.id.encode(), pid.encode()):
                    found = p
        if found is None or found.node != caller.node:
            # unknown, malformed or another node's: answered alike, and left alone
            self.sweep(mono)
            self._refuse(base, 404, "no_such_pending", "no such pending action",
                         pending_id=pid if ok_id else None)
        p = found
        base = dict(base, terminal_id=p.terminal_id, pending_action=p.action,
                    department_id=p.department_id)
        info = dict(pending_id=p.id, tier=p.tier, workspace=p.workspace_label,
                    prompt_text=p.prompt_text, prompt_hash=p.prompt_hash,
                    **self._payload_fields(p.action, p.payload))
        if p.expired(mono):
            self.sweep(mono)                         # its `expire` line, then the drop
            self._pending.pop(p.id, None)
            self._write(dict(base, result="expired", code="expired", **info))
            raise Refusal(410, "expired", "the confirmation window (60 s) has passed")
        self.sweep(mono)
        if not hmac.compare_digest(p.hash.encode(), h.encode()):
            self._refuse(base, 409, "hash_mismatch", "the hash does not match the pending action",
                         **info)                     # the pending stays
        self._write(dict(base, result="cancelled", **info))    # audit BEFORE the removal
        self._pending.pop(p.id, None)
        return 200, {"cancelled": True, "pending_id": p.id}

    def _compare(self, base, action, before, after, decision, prompt_hash):
        if after is None:
            self._refuse(base, 409, "pane_gone", "the pane is gone")
        d2 = decide_tier(action, after, self.departments(), keys=None)
        if not d2.allowed or d2.tier != decision.tier or d2.department_id != decision.department_id \
                or after.fingerprint() != before.fingerprint():
            self._refuse(base, 409, "state_changed", "the pane changed; look again",
                         **self._view_fields(after))

    # ------------------------------------------------------------ send
    def _send(self, base, action, payload, view, tier, pending_id, prompt_hash, prompt_text, caller):
        info = dict(tier=tier, pending_id=pending_id, prompt_hash=prompt_hash,
                    prompt_text=prompt_text, **self._payload_fields(action, payload),
                    **self._view_fields(view))
        base = dict(base, action=action, terminal_id=view.terminal_id)
        self._write(dict(base, result="sending", **info))          # audit BEFORE acting
        try:
            if action == TEXT and view.agent:
                self._input.agent_prompt(view.pane_id, payload)
            elif action == TEXT:
                self._input.send_text(view.pane_id, payload)
                self._input.send_keys(view.pane_id, ["enter"])
            elif action == KEYS:
                self._input.send_keys(view.pane_id, list(payload))
            else:
                self._input.send_keys(view.pane_id, [payload])
        except HerdrError as e:
            self._after(dict(base, result="failed", code=e.code, **info))
            code = "agent_blocked" if e.code == "agent_blocked" else "herdr_refused"
            raise Refusal(409, code, "herdr refused the input (%s)" % e.code)
        except (HerdrConnectionError, OSError, InputRefused) as e:
            self._after(dict(base, result="failed", code=type(e).__name__, **info))
            raise Refusal(502, "herdr_unavailable",
                          "herdr did not confirm the input; read the pane before retrying")
        now = self.clock()
        self._after(dict(base, result="sent", **info))
        self._last_sent[view.terminal_id] = {"text": _last_sent_text(action, payload),
                                             "at": now, "device": caller.device_name}
        if tier == T3T:
            self._sensitive_push(caller, view, action, payload, base.get("department_id"))
        return 200, {"sent": True, "tier": tier, "action": action, "terminal_id": view.terminal_id,
                     "pending_id": pending_id,
                     "note": "admitted to herdr's queue; watch the pane's revision"}

    def _after(self, rec):
        """Audit line after the send: best effort, the send already happened."""
        try:
            self.audit.append(rec)
        except Exception:
            sys.stderr.write("console-bridge: control audit (after send) failed\n")

    # ------------------------------------------------------------ sensitive push
    def _sensitive_push(self, caller, view, action, payload, department_id=None):
        if self.notifier is None:
            return
        if action == TEXT:
            first = filter_push_text(payload) or "(text hidden)"
        elif action == KEYS:
            first = "keys " + " ".join(payload)
        else:
            first = "approved option " + payload
        where = filter_push_text("%s %s" % (view.workspace_label, view.pane_id)) or view.pane_id
        device = filter_push_text(caller.device_name or "") or "a device"
        text = "%s sent to %s: %s" % (device, where, first)
        text = filter_push_text(text) or "%s sent to %s" % (device, where)

        def push():
            ok = False
            try:
                ok = bool(self.notifier.send(self.server_id, "Sensitive action sent", "default", text,
                                             now=self.clock()))
            except Exception:
                ok = False
            self._after({"event": "control", "action": "sensitive_push", "server": self.server_id,
                         "device": caller.device_name, "node": caller.node,
                         "terminal_id": view.terminal_id,
                         "department_id": department_id,
                         "result": "pushed" if ok else "push_failed"})
        if self.push_async:
            threading.Thread(target=push, name="sensitive-push", daemon=True).start()
        else:
            push()

    # ------------------------------------------------------------ small helpers
    @staticmethod
    def _payload_fields(action, payload):
        if action in LIFECYCLE_ACTIONS:
            return lifecycle_fields(payload, mask=True, with_hash=True)   # G1: masked + hash
        if action == TEXT:
            return {"text": cut_text(payload)}
        if action == KEYS:
            return {"keys": list(payload)}
        return {"option": payload}

    @staticmethod
    def _view_fields(view):
        if view is None:
            return {}
        return {"pane_id": view.pane_id, "workspace": view.workspace_label,
                "herdr_status": view.herdr_status, "agent": view.agent}


def _place(departments, view):
    """The department a pane sits in (workspace label, then cwd), or None. Audit lines only."""
    if view is None:
        return None
    try:
        return dept_mod.match_department(list(departments or []), view.workspace_label or None,
                                         view.cwd)
    except Exception:
        return None


def _last_sent_text(action, payload):
    if action == TEXT:
        line = (cut_text(payload) or "").strip().split("\n")[0]
        return line[:200]
    if action == KEYS:
        return "keys: " + " ".join(payload)
    return "approved: " + payload


def seed_last_sent(audit_dir, max_lines=20000):
    """{terminal_id: {text, at, device}} from `sent` control lines in the last two months."""
    from datetime import datetime
    out = {}
    try:
        files = sorted(n for n in os.listdir(audit_dir) if n.endswith(".jsonl"))[-2:]
    except OSError:
        return out
    for name in files:
        try:
            with open(os.path.join(audit_dir, name), "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-max_lines:]
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("event") != "control" or rec.get("result") != "sent":
                continue
            tid, ts = rec.get("terminal_id"), rec.get("ts")
            if not isinstance(tid, str) or not isinstance(ts, str):
                continue
            try:
                at = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            action = rec.get("action")
            if action == TEXT:
                payload = rec.get("text") or ""
            elif action == KEYS:
                payload = rec.get("keys") or []
            else:
                payload = rec.get("option") or ""
            try:
                text = _last_sent_text(action, payload)
            except TypeError:
                continue
            if tid not in out or at >= out[tid]["at"]:
                out[tid] = {"text": text, "at": at, "device": rec.get("device")}
    return out


# ---------------------------------------------------------------- routes
_ALLOWED_KEYS = {
    TEXT: {"terminal_id", "text"},
    KEYS: {"terminal_id", "keys"},
    APPROVE: {"terminal_id", "option", "prompt_hash"},
    "confirm": {"id", "hash", "typed_name"},
    "cancel": {"hash"},
}


def install(rt, controller: Controller):
    """Register the control routes on rt.app.router. Devices only; browsers refused."""
    router = rt.app.router

    def guard(kind, fn, post=True):
        def handler(ctx):
            rt.touch(ctx.caller)
            if ctx.caller.role != auth.ROLE_DEVICE:
                return 403, {"error": "forbidden"}
            if ctx.headers.get("Origin") is not None:
                try:
                    controller.audit.append(dict(controller._base(ctx.caller, kind), result="refused",
                                                 code="browser_origin"))
                except Exception:
                    return 503, {"error": "unavailable"}
                return 403, {"error": "forbidden"}
            if not post:
                return fn(ctx)
            ctype = (ctx.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return 415, {"error": "bad request", "field": "Content-Type"}
            try:
                length = int(ctx.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > CONTROL_MAX_BODY:
                return 413, {"error": "body too large"}
            body = ctx.body
            if not isinstance(body, dict):
                return 400, {"error": "bad request", "field": "body"}
            unknown = set(body) - _ALLOWED_KEYS[kind]
            if unknown:
                return 400, {"error": "bad request", "field": sorted(unknown)[0]}
            return fn(ctx, body)
        return handler

    router.add("POST", "/v1/input/text",
               guard(TEXT, lambda ctx, b: controller.request(ctx.caller, TEXT, b)))
    router.add("POST", "/v1/input/keys",
               guard(KEYS, lambda ctx, b: controller.request(ctx.caller, KEYS, b)))
    router.add("POST", "/v1/approve",
               guard(APPROVE, lambda ctx, b: controller.request(ctx.caller, APPROVE, b)))
    router.add("POST", "/v1/confirm",
               guard("confirm", lambda ctx, b: controller.confirm(ctx.caller, b)))
    router.add("GET", "/v1/pending",
               guard("pending", lambda ctx: controller.pending_for(ctx.caller), post=False))
    router.add("POST", "/v1/pending/<id>/cancel",
               guard("cancel", lambda ctx, b: controller.cancel(ctx.caller, ctx.params.get("id"), b)))
