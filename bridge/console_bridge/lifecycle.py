"""Start and stop sessions and departments, bridge half (C3; plan sections 3, 6, 8, decision 14.4).

DESIGN NOTE
===========
What herdr offers (docs in notes/agent-console-e1-files, herdr 0.9.x):
  * Starting: `agent.start` / `herdr agent start <name> --kind K --pane ID [-- args]` only turns an
    *existing* idle shell pane into an agent; the layout (workspace, tab, pane) must be made
    first with `workspace create` / `tab create` / `pane split`. So "start a department" is a
    small sequence that belongs to the department, not to the bridge.
  * Stopping: herdr has no "agent stop". There are `pane.close` / `tab close` / `workspace close`
    (they kill whatever runs there, immediately: not graceful) and `pane.release_agent` (only
    forgets the agent). An agent stops gracefully when it is told to exit (`/exit` for Claude Code).

What the bridge does (the most conservative choice where the plan is silent):
  * **Department start / stop = run the department's recipe.** The recipe is data in the
    server's own `departments.json` (`start` / `stop`), an **argv list** (or `{"argv": [...],
    "allow_multiple": bool, "timeout_s": n}`). A plain string recipe is refused: it would need
    shell splitting. The app names only the department id and the action; nothing from the
    request ever goes into argv. It runs with `subprocess` (`shell=False`), `cwd` = the
    department folder (`<agents_root>/<basename(folder)>`), a minimal environment (PATH, HOME,
    LANG, USER/LOGNAME), stdin closed, output captured (first line secret-cut into the audit),
    its own process group, and a timeout (default 60 s, at most 300 s; the group is killed on
    timeout). A department without that recipe is refused (no fallback).
  * **Session stop = the fixed text `/exit` sent as `agent.prompt` to that agent pane**, through
    C1's input client (`Controller.send_exit`). Only an agent pane that is idle or done can be
    stopped this way (herdr refuses `agent.prompt` while blocked; a working agent would only queue
    it): the app first interrupts with Esc / Ctrl+C (Tier 2, C1). No pane is ever closed.
  * **Session start (one pane) is not offered** in version 1: it would need `agent.start` with an
    agent kind and arguments for a free shell pane, i.e. a second kind of recipe. A department's
    `start` recipe covers starting its session. (Constant `SESSION_START` is reserved.)
  * **No new herdr method.** C1's input client keeps its allow-list unchanged (`pane.send_text`,
    `pane.send_keys`, `agent.prompt`); the lifecycle herdr call is `agent.prompt` with `/exit`.
    Whatever a recipe runs (e.g. `herdr agent start ...`) is the server owner's config, not a
    bridge code path. Recipes that would call herdr's never-list (server commands such as stop
    or config reload, plugin or integration install, takeover, scrollback edits) are refused.

Tiers (decided here, from the mapping and a fresh herdr read, never from the request):
  * stop one session: 2; start / stop a whole department: 3 (type the department's name);
  * anything in a sensitive department (department `sensitive: true`, or for a pane, any of its
    workspace label, cwd or foreground cwd placing it in one): 3T (5 s wait, typed name, one
    confirm per action, push after).
  Every action is a pending in C1's table, confirmed with C1's `POST /v1/confirm` (same node,
  60 s, once, hash of action + server + terminal + {department, exact argv or text}).

Guards (checked at the request and again at the confirm):
  * `start` is refused while the usage pause flag exists (decision 14.9); `stop` is allowed;
  * `start` is refused while the department already has a live agent session (duplicate), unless
    the recipe says `allow_multiple`;
  * unknown department, no such recipe, a department whose `server_id` isn't this server, a
    missing department folder, a recipe that changed since the request: refused;
  * one run per department at a time; 6 lifecycle requests a minute per device (C1's limiter).
  * intervals (rate limit, pending expiry, 3T wait) use the controller's monotonic clock; this
    module's `clock` is the wall clock, for display only (SR1 F10).
  * recipe output is read in chunks; bytes past 64 KiB are discarded as they arrive (SR1 F13).
Audit before acting: `received`, `refused`, `pending`, then `running` / `sending` written before
the recipe or `/exit` goes; if that line can't be written nothing runs (503). After: `done`,
`failed`, `timeout` or `sent`, with exit code and a secret-cut first line of output.
"""
from __future__ import annotations

import dataclasses
import os
import re
import secrets
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Optional

from . import control, proc_safety
from .control import (DEPARTMENT_START, DEPARTMENT_STOP, EXIT_TEXT, KEYS, PENDING_TTL_S,
                      SESSION_STOP, T2, T3, T3T, AuditDown, Deferred, Pending, RateLimiter,
                      Refusal, action_hash, cut_text, decide_tier)
from .herdr_client import HerdrConnectionError, HerdrError
from .readers import departments as dept_mod
from .readers import usage as usage_mod
from .secret_filter import filter_push_text, looks_secret

DEFAULT_TIMEOUT_S = 60.0
LIFECYCLE_PER_MIN = 6
OUTPUT_MAX = 64 * 1024
READ_CHUNK = 8192
FIRST_LINE_MAX = 200
KILL_WAIT_S = 5.0

START, STOP = "start", "stop"
_DEPT_ACTIONS = {START: DEPARTMENT_START, STOP: DEPARTMENT_STOP}
_DEPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_TERMINAL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
READY_STATUSES = ("idle", "done")

# herdr subcommands a recipe may never call (the plan's "never" list; section 8)
_NEVER_SUBCOMMANDS = frozenset({"server", "plugin", "integration", "integrations", "update"})
_NEVER_TOKENS = re.compile(r"takeover|scrollback|reload.?config", re.IGNORECASE)


# ---------------------------------------------------------------- running a recipe
@dataclasses.dataclass(frozen=True)
class RunResult:
    exit_code: Optional[int]
    output: str
    timed_out: bool = False
    error: Optional[str] = None       # could not start (e.g. FileNotFoundError)


def _drain(stream, keep, limit):
    """Read `stream` in chunks until EOF; keep at most `limit` bytes in `keep` (a list), discard
    the rest (SR1 F13: a chatty recipe must not grow the bridge's memory).

    Stops on EOF, on anything that is not bytes (FX0: a mocked stream returns a MagicMock
    forever, whose len() is 0, and the loop never ended) and on any exception."""
    total = 0
    try:
        while True:
            chunk = stream.read(READ_CHUNK)
            if not isinstance(chunk, (bytes, bytearray)) or not chunk:
                break
            if total < limit:
                keep.append(bytes(chunk[:limit - total]))
            total += len(chunk)
    except Exception:
        pass


def subprocess_runner(argv, cwd, env, timeout):
    """Run argv (no shell) in cwd with env; kill its process group after `timeout` seconds.

    Output is read in chunks by a reader thread and everything past OUTPUT_MAX is discarded as
    it arrives. On timeout the whole process group gets SIGKILL (children too, which also
    closes the pipe so the reader ends).

    FX0: the child is waited for WITHOUT being reaped until the end, so its pid and process group
    stay reserved while a group kill may still be needed; every signal goes through
    `proc_safety.kill_child_group`, which refuses anything that isn't our own unreaped child."""
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, env=env, shell=False,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, close_fds=True, start_new_session=True,
                                bufsize=0)
    except (OSError, ValueError) as e:
        return RunResult(None, "", False, type(e).__name__)
    keep = []
    reader = threading.Thread(target=_drain, args=(proc.stdout, keep, OUTPUT_MAX),
                              name="lifecycle-output", daemon=True)
    reader.start()
    timed_out = False
    if not proc_safety.wait_exit_unreaped(proc, timeout):
        timed_out = True
        _kill_group(proc)
        proc_safety.wait_exit_unreaped(proc, KILL_WAIT_S)
    # A child that left the group running could hold the pipe open: kill the group (the leader
    # is not reaped yet, so the group id is still ours), then stop waiting for the reader.
    reader.join(KILL_WAIT_S)
    if reader.is_alive():
        _kill_group(proc)
        reader.join(KILL_WAIT_S)
    try:
        proc.wait(timeout=KILL_WAIT_S)               # reap
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.stdout.close()
    except OSError:
        pass
    code = proc.returncode if type(proc.returncode) is int else None
    return RunResult(code, _decode(b"".join(keep)), timed_out, None)


def _kill_group(proc):
    """SIGKILL the child's process group, only through the guarded helper."""
    return proc_safety.kill_child_group(proc, signal.SIGKILL)


def _decode(raw):
    return (raw or b"")[:OUTPUT_MAX].decode("utf-8", errors="replace")


def first_line(output):
    """The first non-empty output line, secret-cut, at most 200 characters."""
    for line in (output or "").splitlines():
        line = line.strip()
        if line:
            line = line[:FIRST_LINE_MAX]
            if looks_secret(line):
                return "(hidden: looks like a secret)"
            return cut_text(line)
    return ""


def minimal_env(home):
    env = {"HOME": home, "LANG": "C.UTF-8",
           "PATH": os.pathsep.join([os.path.join(home, ".local", "bin"), "/opt/homebrew/bin",
                                    "/usr/local/bin", "/usr/bin", "/bin"])}
    for k in ("USER", "LOGNAME"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


# ---------------------------------------------------------------- recipes (pure)
@dataclasses.dataclass(frozen=True)
class Plan:
    department: Any
    action: str                  # DEPARTMENT_START / DEPARTMENT_STOP
    argv: tuple                  # exactly what will run (only ~ expanded)
    cwd: str
    timeout_s: float
    allow_multiple: bool
    tier: str
    typed_name: str
    sensitive: bool

    def fingerprint(self):
        return (self.action, self.argv, self.cwd, self.timeout_s, self.allow_multiple, self.tier,
                self.typed_name)

    def payload(self):
        return {"department": self.department.id, "argv": list(self.argv)}


class Problem(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(code)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def recipe_parts(recipe):
    """(argv tuple, allow_multiple, timeout_s) or Problem. Strings are refused (no splitting)."""
    if recipe is None:
        raise Problem(409, "no_recipe", "the department has no recipe for that action")
    if isinstance(recipe, dept_mod.Recipe):
        argv, multiple, timeout = recipe.argv, recipe.allow_multiple, recipe.timeout_s
    elif isinstance(recipe, tuple) and recipe and all(isinstance(a, str) and a for a in recipe):
        argv, multiple, timeout = recipe, False, None
    else:
        raise Problem(409, "recipe_not_argv",
                      "the recipe must be an argv list in departments.json (no shell strings)")
    if never_listed(argv):
        raise Problem(409, "recipe_refused", "the recipe calls something on the never list")
    t = float(timeout) if timeout else DEFAULT_TIMEOUT_S
    t = min(max(t, 1.0), float(dept_mod.RECIPE_MAX_TIMEOUT_S))
    return tuple(argv), bool(multiple), t


def never_listed(argv):
    """True if argv calls herdr's never list (server stop/reload, plugins, takeover, ...)."""
    if any(_NEVER_TOKENS.search(a) for a in argv):
        return True
    if os.path.basename(argv[0]) == "herdr":
        words = [a for a in argv[1:] if not a.startswith("-")]
        if words and words[0] in _NEVER_SUBCOMMANDS:
            return True
    return False


def expand_argv(argv, home):
    """Only a leading `~` is expanded (config data); nothing else is touched."""
    return tuple(home + a[1:] if a == "~" or a.startswith("~/") else a for a in argv)


def pane_departments(view, depts):
    """Every department a pane is placed in (workspace label, cwd, foreground cwd)."""
    out = set()
    for label, path in ((view.workspace_label or None, None), (None, view.cwd),
                        (None, view.foreground_cwd)):
        if label or path:
            d = dept_mod.match_department(depts, label, path)
            if d:
                out.add(d)
    return out


def live_sessions(snapshot, dept_id, depts):
    """terminal ids of live agent panes placed in this department (duplicate check)."""
    out = []
    for pane in (snapshot or {}).get("panes", []):
        tid = pane.get("terminal_id")
        if not tid:
            continue
        v = control.view_from_snapshot(snapshot, tid)
        if v is None or not v.agent or v.herdr_status == "unknown":
            continue
        if dept_id in pane_departments(v, depts):
            out.append(tid)
    return sorted(out)


def decide_session_stop(view, depts, server_id):
    """(tier, typed_name, department) for stopping this pane's agent, or Problem."""
    if view is None:
        raise Problem(404, "unknown_pane", "no such pane on this server")
    if not view.agent:
        raise Problem(409, "not_agent", "only an agent session can be stopped")
    d = decide_tier(KEYS, view, depts)          # same placement and sensitive rules as C1
    if not d.allowed:
        raise Problem(409, d.code, d.message)
    dept = next(x for x in depts if x.id == d.department_id)
    if dept.server_id != server_id:
        raise Problem(409, "wrong_server", "that department runs on %s" % dept.server_id)
    if view.herdr_status == "blocked":
        raise Problem(409, "agent_blocked", "the agent is showing a prompt; answer or Esc it first")
    if view.herdr_status not in READY_STATUSES:
        raise Problem(409, "agent_busy", "the agent is %s; interrupt it (Esc) first"
                      % view.herdr_status)
    tier = T3T if d.sensitive else T2
    return tier, (dept.name if tier == T3T else None), dept


# ---------------------------------------------------------------- the lifecycle handler
class Lifecycle:
    def __init__(self, controller, server_id: str, departments: Callable[[], list],
                 agents_root: str, pause_path: str, notifier=None, *,
                 runner: Callable = subprocess_runner, clock: Callable[[], float] = time.time,
                 home: Optional[str] = None, push_async: bool = True):
        self.ctl = controller
        self.server_id = server_id
        self.departments = departments
        self.agents_root = os.path.expanduser(agents_root)
        self.pause_path = pause_path
        self.notifier = notifier
        self.runner = runner
        self.clock = clock
        self.home = home or os.path.expanduser("~")
        self.push_async = push_async
        self._limit = RateLimiter(LIFECYCLE_PER_MIN)
        self._running = set()
        self._run_lock = threading.Lock()
        controller.attach_lifecycle(self)

    # ------------------------------------------------------------ audit helpers
    def _base(self, caller, action, **kw):
        return dict({"event": "lifecycle", "action": action, "server": self.server_id,
                     "device": caller.device_name, "node": caller.node, "user": caller.user,
                     "department_id": None}, **kw)

    def _refuse(self, base, problem, **fields):
        self.ctl._write(dict(base, result="refused", code=problem.code, **fields))
        raise Refusal(problem.status, problem.code, problem.message, problem.extra)

    def _rate_problem(self, caller, mono):
        """The 429 for the starts/stops limit; `retry_after` goes to the body (and from there
        to the Retry-After header), not to the audit line (CR1)."""
        wait = self._limit.retry_after(caller.device_name or caller.node, mono)
        return Problem(429, "rate_limited", "at most %d starts/stops a minute" % LIFECYCLE_PER_MIN,
                       {"retry_after": wait})

    def _wrap(self, fn, *args):
        with self.ctl.lock:
            try:
                return fn(*args)
            except Refusal as r:
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
            except AuditDown:
                return 503, {"error": "unavailable"}

    # ------------------------------------------------------------ entry points (status, body)
    def request_department(self, caller, dept_id, verb):
        return self._wrap(self._request_department, caller, dept_id, verb)

    def request_session_stop(self, caller, terminal_id):
        return self._wrap(self._request_session_stop, caller, terminal_id)

    # ------------------------------------------------------------ planning
    def _plan(self, action, dept_id, check_guards=True):
        depts = list(self.departments() or [])
        dept = next((d for d in depts if d.id == dept_id), None)
        if dept is None:
            raise Problem(404, "unknown_department", "no such department")
        if dept.server_id != self.server_id:
            raise Problem(409, "wrong_server", "that department runs on %s" % dept.server_id)
        recipe = dept.start if action == DEPARTMENT_START else dept.stop
        argv, multiple, timeout = recipe_parts(recipe)
        argv = expand_argv(argv, self.home)
        cwd = os.path.join(self.agents_root, os.path.basename(dept.folder))
        if not os.path.isdir(cwd):
            raise Problem(409, "no_folder", "the department folder is missing on this server")
        tier = T3T if dept.sensitive else T3
        plan = Plan(department=dept, action=action, argv=argv, cwd=cwd, timeout_s=timeout,
                    allow_multiple=multiple, tier=tier, typed_name=dept.name, sensitive=dept.sensitive)
        if check_guards and action == DEPARTMENT_START:
            self._start_guards(plan, depts)
        return plan

    def _start_guards(self, plan, depts):
        if usage_mod.is_paused(self.pause_path):
            raise Problem(409, "paused", "usage is at a floor: new work is paused (stop still works)")
        if plan.allow_multiple:
            return
        try:
            snap = self.ctl.reader.snapshot()
        except (HerdrError, HerdrConnectionError, OSError) as e:
            raise Problem(502, "herdr_unavailable", "herdr could not be read: %s" % type(e).__name__)
        live = live_sessions(snap, plan.department.id, depts)
        if live:
            raise Problem(409, "duplicate", "the department already has a live session",
                          {"live_terminal_ids": live})

    # ------------------------------------------------------------ department request
    def _request_department(self, caller, dept_id, verb):
        now, mono = self.clock(), self.ctl.mono()    # wall: display; mono: intervals (F10)
        self.ctl.sweep(mono)
        action = _DEPT_ACTIONS.get(verb)
        did = dept_id if isinstance(dept_id, str) and _DEPT_ID_RE.match(dept_id) else None
        base = self._base(caller, action or "department_" + str(verb)[:16], department_id=did)
        self.ctl._write(dict(base, result="received"))
        if action is None or did is None:
            self._refuse(base, Problem(400, "bad_request", "unknown department id or action"))
        if not self._limit.allow(caller.device_name or caller.node, mono):
            self._refuse(base, self._rate_problem(caller, mono))
        try:
            plan = self._plan(action, did)
        except Problem as p:
            self._refuse(base, p)
        payload = plan.payload()
        p = Pending(id=secrets.token_urlsafe(24),
                    hash=action_hash(action, self.server_id, "", payload),
                    tier=plan.tier, action=action, terminal_id="", payload=payload,
                    prompt_hash=None, prompt_text=None, node=caller.node,
                    device=caller.device_name, user=caller.user, created=now,
                    expires=now + PENDING_TTL_S, typed_name=plan.typed_name,
                    department_id=did, workspace_label="", fingerprint=plan.fingerprint(),
                    kind="lifecycle", t0=mono)
        return self.ctl.open_pending(caller, base, p, {"cwd": plan.cwd, "sensitive": plan.sensitive})

    # ------------------------------------------------------------ session request
    def _request_session_stop(self, caller, terminal_id):
        now, mono = self.clock(), self.ctl.mono()    # wall: display; mono: intervals (F10)
        self.ctl.sweep(mono)
        tid = terminal_id if isinstance(terminal_id, str) and _TERMINAL_RE.match(terminal_id) else None
        base = self._base(caller, SESSION_STOP, terminal_id=tid)
        self.ctl._write(dict(base, result="received"))
        if tid is None:
            self._refuse(base, Problem(400, "bad_request", "a valid terminal_id is required"))
        if not self._limit.allow(caller.device_name or caller.node, mono):
            self._refuse(base, self._rate_problem(caller, mono))
        view = self.ctl.observe(tid)
        fields = self.ctl._view_fields(view)
        depts = list(self.departments() or [])
        base = dict(base, department_id=control._place(depts, view))
        try:
            tier, typed, dept = decide_session_stop(view, depts, self.server_id)
        except Problem as p:
            self._refuse(base, p, **fields)
        base = dict(base, department_id=dept.id)
        payload = {"department": dept.id, "text": EXIT_TEXT}
        p = Pending(id=secrets.token_urlsafe(24),
                    hash=action_hash(SESSION_STOP, self.server_id, tid, payload),
                    tier=tier, action=SESSION_STOP, terminal_id=tid, payload=payload,
                    prompt_hash=None, prompt_text=None, node=caller.node,
                    device=caller.device_name, user=caller.user, created=now,
                    expires=now + PENDING_TTL_S, typed_name=typed, department_id=dept.id,
                    workspace_label=view.workspace_label, fingerprint=view.fingerprint(),
                    kind="lifecycle", t0=mono)
        return self.ctl.open_pending(caller, base, p, fields)

    # ------------------------------------------------------------ confirm (lock held)
    def confirmed(self, caller, p, confirm_base, info):
        """Called by Controller._confirm after node/expiry/hash/typed-name checks passed."""
        if p.action == SESSION_STOP:
            return self._confirm_session_stop(caller, p, confirm_base, info)
        return self._confirm_department(caller, p, confirm_base, info)

    def _confirm_department(self, caller, p, confirm_base, info):
        try:
            plan = self._plan(p.action, p.department_id)
        except Problem as e:
            self._refuse(confirm_base, e, **info)
        if plan.fingerprint() != p.fingerprint or plan.payload() != p.payload:
            self._refuse(confirm_base, Problem(409, "state_changed",
                                               "the recipe changed since the request"), **info)
        with self._run_lock:
            if plan.department.id in self._running:
                self._refuse(confirm_base, Problem(409, "busy",
                                                   "a start or stop of this department is running"),
                             **info)
            base = self._base(caller, p.action, department_id=plan.department.id)
            # audit lines: masked argv + hash of the raw argv (G1); the runner gets plan.argv raw
            run_info = dict(tier=p.tier, pending_id=p.id, argv=control.mask_argv(plan.argv),
                            argv_hash=control.argv_hash(plan.argv), cwd=plan.cwd,
                            timeout_s=plan.timeout_s)
            self.ctl._write(dict(base, result="running", **run_info))   # audit BEFORE acting
            self._running.add(plan.department.id)
        return Deferred(lambda: self._run(caller, p, plan, base, run_info))

    def _run(self, caller, p, plan, base, run_info):
        try:
            res = self.runner(plan.argv, plan.cwd, minimal_env(self.home), plan.timeout_s)
        except Exception as e:                       # a broken runner is a failed run
            res = RunResult(None, "", False, type(e).__name__)
        finally:
            with self._run_lock:
                self._running.discard(plan.department.id)
        line = first_line(res.output)
        if res.timed_out:
            result, status, code = "timeout", 504, "recipe_timeout"
        elif res.error is not None or res.exit_code != 0:
            result, status, code = "failed", 502, "recipe_failed"
        else:
            result, status, code = "done", 200, None
        self.ctl._after(dict(base, result=result, exit_code=res.exit_code,
                             output_first_line=line, error=res.error, **run_info))
        if plan.sensitive:
            self._sensitive_push(caller, p.action, plan.department.name, result, plan.department.id)
        body = {"action": p.action, "department_id": plan.department.id, "tier": p.tier,
                "pending_id": p.id, "result": result, "exit_code": res.exit_code,
                "output_first_line": line}
        if code is None:
            return 200, dict(body, done=True)
        return status, dict(body, error="refused", code=code,
                            message="the %s recipe %s" % (
                                "start" if p.action == DEPARTMENT_START else "stop",
                                "timed out" if res.timed_out else "failed"))

    def _confirm_session_stop(self, caller, p, confirm_base, info):
        view = self.ctl.observe(p.terminal_id)
        try:
            tier, _typed, dept = decide_session_stop(view, list(self.departments() or []),
                                                     self.server_id)
        except Problem as e:
            if e.code == "unknown_pane":
                e = Problem(409, "pane_gone", "the pane is gone")
            self._refuse(confirm_base, e, **dict(info, **self.ctl._view_fields(view)))
        if tier != p.tier or view.fingerprint() != p.fingerprint or dept.id != p.department_id:
            self._refuse(confirm_base, Problem(409, "state_changed",
                                               "the pane changed since the request"),
                         **dict(info, **self.ctl._view_fields(view)))
        base = self._base(caller, SESSION_STOP, terminal_id=p.terminal_id, department_id=dept.id)
        sinfo = dict(tier=p.tier, pending_id=p.id, text=EXIT_TEXT, **self.ctl._view_fields(view))
        self.ctl._write(dict(base, result="sending", **sinfo))        # audit BEFORE acting
        try:
            self.ctl.send_exit(view.pane_id)
        except HerdrError as e:
            self.ctl._after(dict(base, result="failed", code=e.code, **sinfo))
            raise Refusal(409, "herdr_refused", "herdr refused the stop (%s)" % e.code)
        except (HerdrConnectionError, OSError, control.InputRefused) as e:
            self.ctl._after(dict(base, result="failed", code=type(e).__name__, **sinfo))
            raise Refusal(502, "herdr_unavailable",
                          "herdr did not confirm the stop; read the pane before retrying")
        self.ctl._after(dict(base, result="sent", **sinfo))
        if p.tier == T3T:
            self._sensitive_push(caller, SESSION_STOP, dept.name, "sent", dept.id)
        return 200, {"sent": True, "action": SESSION_STOP, "terminal_id": p.terminal_id,
                     "tier": p.tier, "pending_id": p.id,
                     "note": "/exit admitted to herdr's queue; watch the pane"}

    # ------------------------------------------------------------ sensitive push
    def _sensitive_push(self, caller, action, dept_name, result, department_id=None):
        if self.notifier is None:
            return
        device = filter_push_text(caller.device_name or "") or "a device"
        text = "%s: %s %s (%s)" % (device, action.replace("_", " "), dept_name, result)
        text = filter_push_text(text) or "%s: %s (%s)" % (device, action, result)

        def push():
            ok = False
            try:
                ok = bool(self.notifier.send(self.server_id, "Sensitive lifecycle action", "default",
                                             text, now=self.clock()))
            except Exception:
                ok = False
            self.ctl._after({"event": "lifecycle", "action": "sensitive_push", "server": self.server_id,
                             "device": caller.device_name, "node": caller.node,
                             "department_id": department_id,
                             "pushed_for": action, "result": "pushed" if ok else "push_failed"})
        if self.push_async:
            threading.Thread(target=push, name="lifecycle-sensitive-push", daemon=True).start()
        else:
            push()
