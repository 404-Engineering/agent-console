"""Read-only herdr client, in-memory state store and event feed (plan sections 2 to 4).

herdr speaks newline-delimited JSON over a Unix socket (default
``~/.config/herdr/herdr.sock``). This module:

* ``HerdrClient``: request/response calls, matched by id, with timeouts. It can
  only call a fixed list of READ methods. It has no way to send input, keys or
  lifecycle commands; C1 adds those later, separately.
* ``StateStore``: thread-safe store of sessions keyed by ``(server_id,
  terminal_id)`` with a change counter ("what changed since N").
* ``HerdrFeed``: a thread that takes a snapshot, subscribes to events, keeps the
  store current, re-snapshots on ``events_lost`` and reconnects with backoff.

Standard library only. Tests use a fake server on a temporary Unix socket.
"""

from __future__ import annotations

import itertools
import json
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import prompt_parse
from . import state as state_mod
from .model import Server, Session, Workspace

DEFAULT_SOCKET = os.path.join("~", ".config", "herdr", "herdr.sock")

# The only methods this client will ever send.
READ_METHODS = frozenset({
    "ping",
    "session.snapshot",
    "agent.list",
    "pane.list",
    "pane.read",
    "pane.process_info",
    "events.subscribe",
})

READ_SOURCES = ("visible", "recent", "recent_unwrapped", "detection")
READ_FORMATS = ("text", "ansi")

# Lifecycle subscriptions that need no pane_id. pane.agent_status_changed needs a
# pane_id, so it is added per pane (and re-added when pane.created arrives).
LIFECYCLE_SUBSCRIPTIONS = (
    "workspace.created", "workspace.updated", "workspace.renamed", "workspace.closed",
    "tab.created", "tab.closed", "tab.renamed",
    "pane.created", "pane.updated", "pane.closed", "pane.moved", "pane.exited",
    "pane.agent_detected",
    "layout.updated",
)
# Events that carry no state change worth a re-read.
IGNORED_EVENTS = frozenset({
    "pane.focused", "workspace.focused", "tab.focused", "pane.scroll_changed",
    "pane.output_matched", "workspace.metadata_updated",
})


class HerdrError(Exception):
    """herdr answered with an error response."""

    def __init__(self, code: str, message: str = ""):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


class HerdrEventsLost(HerdrError):
    pass


class HerdrConnectionError(Exception):
    """The socket could not be reached, timed out, or closed."""


class HerdrTimeout(HerdrConnectionError):
    pass


def _loads(line: bytes) -> Dict[str, Any]:
    try:
        obj = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HerdrConnectionError("bad JSON from herdr: %s" % exc)
    if not isinstance(obj, dict):
        raise HerdrConnectionError("unexpected non-object line from herdr")
    return obj


class _LineSocket:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = b""

    def read_line(self, timeout: float) -> Optional[bytes]:
        """Return one line, or None if nothing complete arrived within timeout."""
        deadline = time.monotonic() + timeout
        while True:
            nl = self.buf.find(b"\n")
            if nl >= 0:
                line, self.buf = self.buf[:nl], self.buf[nl + 1:]
                if not line.strip():
                    continue
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return None
            except OSError as exc:
                raise HerdrConnectionError("read failed: %s" % exc)
            if not chunk:
                raise HerdrConnectionError("herdr closed the connection")
            self.buf += chunk

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class Subscription:
    """An open events.subscribe connection. Iterate with read_event()."""

    def __init__(self, line_sock: _LineSocket):
        self._ls = line_sock

    def read_event(self, timeout: float) -> Optional[Dict[str, Any]]:
        line = self._ls.read_line(timeout)
        if line is None:
            return None
        msg = _loads(line)
        if "error" in msg:
            err = msg["error"] or {}
            code = str(err.get("code", "error"))
            cls = HerdrEventsLost if code == "events_lost" else HerdrError
            raise cls(code, str(err.get("message", "")))
        return msg

    def close(self):
        self._ls.close()


class HerdrClient:
    """Read-only client. One short connection per request."""

    def __init__(self, socket_path: str = DEFAULT_SOCKET, timeout: float = 5.0):
        self.socket_path = os.path.expanduser(socket_path)
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._id_lock = threading.Lock()

    # -- plumbing ---------------------------------------------------------
    def _next_id(self) -> str:
        with self._id_lock:
            return "b2-%d" % next(self._ids)

    def _connect(self, timeout: float) -> _LineSocket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(self.socket_path)
        except socket.timeout:
            sock.close()
            raise HerdrTimeout("connect timed out")
        except OSError as exc:
            sock.close()
            raise HerdrConnectionError("cannot connect to %s: %s" % (self.socket_path, exc))
        return _LineSocket(sock)

    def _send(self, ls: _LineSocket, req_id: str, method: str, params: Dict[str, Any]):
        if method not in READ_METHODS:
            raise ValueError("method not allowed by the read-only client: %s" % method)
        payload = json.dumps({"id": req_id, "method": method, "params": params}, separators=(",", ":"))
        try:
            ls.sock.sendall(payload.encode("utf-8") + b"\n")
        except OSError as exc:
            raise HerdrConnectionError("write failed: %s" % exc)

    def _call(self, method: str, params: Optional[Dict[str, Any]] = None,
              timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = self.timeout if timeout is None else timeout
        req_id = self._next_id()
        ls = self._connect(timeout)
        try:
            self._send(ls, req_id, method, params or {})
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                line = ls.read_line(max(remaining, 0.0)) if remaining > 0 else None
                if line is None:
                    raise HerdrTimeout("no response to %s within %.1fs" % (method, timeout))
                msg = _loads(line)
                if msg.get("id") != req_id:
                    continue                      # not ours: ignore
                if "error" in msg:
                    err = msg["error"] or {}
                    raise HerdrError(str(err.get("code", "error")), str(err.get("message", "")))
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise HerdrConnectionError("response to %s has no result" % method)
                return result
        finally:
            ls.close()

    # -- read methods -----------------------------------------------------
    def ping(self) -> Dict[str, Any]:
        """{'type':'pong','version','protocol','capabilities'}"""
        return self._call("ping")

    def snapshot(self) -> Dict[str, Any]:
        """The snapshot object: workspaces, tabs, panes, layouts, agents."""
        result = self._call("session.snapshot")
        snap = result.get("snapshot")
        if not isinstance(snap, dict):
            raise HerdrConnectionError("session.snapshot response has no snapshot")
        return snap

    def agent_list(self) -> List[Dict[str, Any]]:
        return list(self._call("agent.list").get("agents", []))

    def pane_list(self) -> List[Dict[str, Any]]:
        return list(self._call("pane.list").get("panes", []))

    def pane_read(self, pane_id: str, source: str = "detection", lines: Optional[int] = None,
                  fmt: str = "text") -> Dict[str, Any]:
        source = source.replace("-", "_")      # the docs say recent-unwrapped, the schema recent_unwrapped
        if source not in READ_SOURCES:
            raise ValueError("bad source: %s" % source)
        if fmt not in READ_FORMATS:
            raise ValueError("bad format: %s" % fmt)
        params: Dict[str, Any] = {"pane_id": pane_id, "source": source, "format": fmt}
        if lines is not None:
            params["lines"] = int(lines)
        result = self._call("pane.read", params)
        return result.get("read", result)

    def pane_process_info(self, pane_id: str) -> Dict[str, Any]:
        result = self._call("pane.process_info", {"pane_id": pane_id})
        return result.get("process_info", result)

    def subscribe(self, subscriptions: List[Dict[str, Any]], timeout: Optional[float] = None) -> Subscription:
        """Open a subscription; returns once herdr said subscription_started."""
        timeout = self.timeout if timeout is None else timeout
        req_id = self._next_id()
        ls = self._connect(timeout)
        try:
            self._send(ls, req_id, "events.subscribe", {"subscriptions": subscriptions})
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                line = ls.read_line(max(remaining, 0.0)) if remaining > 0 else None
                if line is None:
                    raise HerdrTimeout("no subscription_started within %.1fs" % timeout)
                msg = _loads(line)
                if "error" in msg:
                    err = msg["error"] or {}
                    code = str(err.get("code", "error"))
                    cls = HerdrEventsLost if code == "events_lost" else HerdrError
                    raise cls(code, str(err.get("message", "")))
                if msg.get("id") == req_id and isinstance(msg.get("result"), dict) \
                        and msg["result"].get("type") == "subscription_started":
                    return Subscription(ls)
        except BaseException:
            ls.close()
            raise


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

_HERDR_FIELDS = ("pane_id", "tab_id", "workspace_id", "agent", "name", "terminal_title", "cwd",
                 "foreground_cwd", "herdr_status", "agent_session", "state_change_seq",
                 "completion_seq", "revision")


def _copy(s: Session) -> Session:
    import copy
    return copy.copy(s)


class StateStore:
    """Thread-safe sessions for one server, keyed (server_id, terminal_id)."""

    def __init__(self, server_id: str, clock: Callable[[], float] = time.time,
                 gone_keep_s: float = 3600.0):
        self.server_id = server_id
        self._clock = clock
        self._gone_keep_s = gone_keep_s
        self._lock = threading.RLock()
        self._sessions: Dict[str, Session] = {}
        self._pane_index: Dict[str, str] = {}
        self._exit_revision: Dict[str, int] = {}
        self._screen_revision: Dict[str, int] = {}
        self._workspaces: Dict[str, Workspace] = {}
        self._changed_at: Dict[Tuple[str, str], int] = {}
        self._counter = 0
        self.server = Server(id=server_id, name=server_id)
        self.events_lost_count = 0
        self.snapshot_count = 0

    # -- change tracking ---------------------------------------------------
    @property
    def counter(self) -> int:
        with self._lock:
            return self._counter

    def _bump(self, key: Tuple[str, str]):
        self._counter += 1
        self._changed_at[key] = self._counter

    def changes_since(self, n: int) -> Tuple[int, List[Session], List[Tuple[str, str]]]:
        """(counter, changed sessions as copies, keys removed since n)."""
        with self._lock:
            changed, removed = [], []
            for key, at in self._changed_at.items():
                if at > n:
                    s = self._sessions.get(key[1])
                    if key[0] == self.server_id and s is not None:
                        changed.append(_copy(s))
                    elif key[0] == self.server_id:
                        removed.append(key)
            return self._counter, changed, removed

    # -- reads --------------------------------------------------------------
    def sessions(self) -> List[Session]:
        with self._lock:
            return [_copy(s) for s in self._sessions.values()]

    def session(self, terminal_id: str) -> Optional[Session]:
        with self._lock:
            s = self._sessions.get(terminal_id)
            return _copy(s) if s else None

    def terminal_for_pane(self, pane_id: str) -> Optional[str]:
        with self._lock:
            return self._pane_index.get(pane_id)

    def workspaces(self) -> List[Workspace]:
        with self._lock:
            return list(self._workspaces.values())

    def live_pane_ids(self) -> List[str]:
        with self._lock:
            return [s.pane_id for s in self._sessions.values() if not s.exited and s.pane_id]

    # -- server health ---------------------------------------------------------
    def set_server_info(self, pong: Dict[str, Any]):
        with self._lock:
            self.server.herdr_version = pong.get("version")
            self.server.protocol = pong.get("protocol")
            self.server.capabilities = dict(pong.get("capabilities") or {})

    def set_reachable(self, reachable: bool):
        with self._lock:
            if reachable:
                self.server.last_seen = self._clock()
            if self.server.reachable != reachable:
                self.server.reachable = reachable
                self._bump((self.server_id, "__server__"))
            else:
                self.server.reachable = reachable

    # -- writes ----------------------------------------------------------------
    def apply_snapshot(self, snap: Dict[str, Any], now: Optional[float] = None):
        now = self._clock() if now is None else now
        with self._lock:
            agents = {a["terminal_id"]: a for a in snap.get("agents", []) if "terminal_id" in a}
            seen: Set[str] = set()
            self._pane_index = {}
            for pane in snap.get("panes", []):
                tid = pane.get("terminal_id")
                if not tid:
                    continue
                seen.add(tid)
                new = Session.from_herdr(self.server_id, pane, agents.get(tid), now=now)
                self._pane_index[new.pane_id] = tid
                old = self._sessions.get(tid)
                if old is None:
                    self._sessions[tid] = new
                    self._bump(new.key)
                    continue
                before = tuple(getattr(old, f) for f in _HERDR_FIELDS) + (old.exited,)
                if new.revision != old.revision:
                    old.last_output_at = now
                # carry bookkeeping over; take herdr's fields from the new record
                for f in _HERDR_FIELDS:
                    setattr(old, f, getattr(new, f))
                old.had_agent = old.had_agent or new.had_agent
                if old.exited and old.revision != self._exit_revision.get(tid, old.revision):
                    old.exited, old.gone_at = False, None
                if old.herdr_status != "blocked":
                    old.prompt_card = None
                after = tuple(getattr(old, f) for f in _HERDR_FIELDS) + (old.exited,)
                if before != after:
                    self._bump(old.key)
            # panes that vanished are gone (herdr restarted, pane closed)
            for tid, s in list(self._sessions.items()):
                if tid in seen:
                    continue
                if not s.exited:
                    s.exited, s.gone_at = True, now
                    self._exit_revision[tid] = s.revision
                    self._bump(s.key)
                elif s.gone_at is not None and now - s.gone_at > self._gone_keep_s:
                    del self._sessions[tid]
                    self._exit_revision.pop(tid, None)
                    self._screen_revision.pop(tid, None)
                    self._bump((self.server_id, tid))
            self._workspaces = {w["workspace_id"]: Workspace.from_herdr(self.server_id, w)
                                for w in snap.get("workspaces", []) if "workspace_id" in w}
            if snap.get("version"):
                self.server.herdr_version = snap.get("version")
            if snap.get("protocol") is not None:
                self.server.protocol = snap.get("protocol")
            self.snapshot_count += 1
        self.set_reachable(True)

    def apply_event(self, name: str, data: Dict[str, Any], now: Optional[float] = None) -> str:
        """Patch the store from one event. Returns "refresh" (re-read the snapshot),
        "resubscribe" (a pane appeared: new per-pane subscription needed) or "none"."""
        now = self._clock() if now is None else now
        data = data or {}
        if name in IGNORED_EVENTS:
            return "none"
        with self._lock:
            pane_id = data.get("pane_id") or (data.get("pane") or {}).get("pane_id")
            tid = self._pane_index.get(pane_id) if pane_id else None
            s = self._sessions.get(tid) if tid else None
            if name == "pane.agent_status_changed" and s is not None:
                status = data.get("agent_status")
                if status and status != s.herdr_status:
                    s.herdr_status = status
                    if status != "blocked":
                        s.prompt_card = None
                    self._bump(s.key)
                if data.get("agent"):
                    s.agent, s.had_agent = data["agent"], True
                return "refresh"
            if name in ("pane.exited", "pane.closed") and s is not None:
                if not s.exited:
                    s.exited, s.gone_at = True, now
                    self._exit_revision[tid] = s.revision
                    self._bump(s.key)
                return "refresh"
            if name == "pane.created":
                return "resubscribe"
        return "refresh"

    # -- screen-derived fields (set by the feed) ----------------------------
    def set_screen(self, terminal_id: str, revision: int, prompt_card: Optional[Dict[str, Any]],
                   idle_question: bool):
        with self._lock:
            s = self._sessions.get(terminal_id)
            if s is None:
                return
            self._screen_revision[terminal_id] = revision
            if s.prompt_card != prompt_card or s.idle_question_shaped != idle_question:
                s.prompt_card, s.idle_question_shaped = prompt_card, idle_question
                self._bump(s.key)

    def needs_screen_read(self, limit: int = 20) -> List[Tuple[str, str, int]]:
        """(terminal_id, pane_id, revision) of live agent panes whose screen we have not read
        at the current revision and whose status could show a prompt (blocked/idle/done)."""
        out = []
        with self._lock:
            for tid, s in self._sessions.items():
                if s.exited or not (s.agent or s.had_agent):
                    continue
                if s.herdr_status not in ("blocked", "idle", "done"):
                    if s.idle_question_shaped:
                        s.idle_question_shaped = False
                    continue
                if self._screen_revision.get(tid) == s.revision and \
                        (s.herdr_status != "blocked" or s.prompt_card is not None):
                    continue
                out.append((tid, s.pane_id, s.revision))
                if len(out) >= limit:
                    break
        return out

    # -- derived state ------------------------------------------------------------
    def derive_all(self, now: Optional[float] = None,
                   stall_limit_s: Callable[[Session], float] = lambda s: state_mod.DEFAULT_STALL_LIMIT_S,
                   open_waiting_item: Callable[[Session], bool] = lambda s: False) -> List[Session]:
        """Copies of every session with state, may_be_waiting, duplicate and stale filled in."""
        now = self._clock() if now is None else now
        with self._lock:
            sessions = [_copy(s) for s in self._sessions.values()]
            reachable, last_seen = self.server.reachable, self.server.last_seen
        stale = state_mod.staleness(reachable, last_seen, now)
        dups = state_mod.find_duplicates(
            (s.key, s.agent_session, not s.exited) for s in sessions)
        for s in sessions:
            kind = (s.prompt_card or {}).get("kind")
            d = state_mod.derive_state(state_mod.StateInput(
                herdr_status=s.herdr_status, now=now, exited=s.exited,
                is_agent=bool(s.agent or s.had_agent), prompt_kind=kind,
                open_waiting_item=open_waiting_item(s),
                idle_question_shaped=s.idle_question_shaped,
                last_output_at=s.last_output_at, stall_limit_s=stall_limit_s(s)))
            s.state, s.may_be_waiting = d.state, d.may_be_waiting
            s.duplicate = s.key in dups
            s.stale, s.stale_age_s = stale.stale, stale.age_s
        return sessions


# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------

class HerdrFeed:
    """Keeps a StateStore current: snapshot, subscribe, re-read on events, reconnect."""

    def __init__(self, client: HerdrClient, store: StateStore, *,
                 snapshot_interval: float = 10.0, poll: float = 0.2,
                 backoff_initial: float = 1.0, backoff_max: float = 30.0,
                 read_screens: bool = True, min_refresh_gap: float = 0.0):
        self.client = client
        self.store = store
        self.snapshot_interval = snapshot_interval
        self.poll = poll
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.read_screens = read_screens
        self.min_refresh_gap = min_refresh_gap
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_error: Optional[str] = None
        self.connect_count = 0
        self.events_seen = 0

    # -- lifecycle ----------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="herdr-feed", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    # -- internals -----------------------------------------------------------
    def _subscriptions(self) -> List[Dict[str, Any]]:
        subs: List[Dict[str, Any]] = [{"type": t} for t in LIFECYCLE_SUBSCRIPTIONS]
        for pane_id in sorted(self.store.live_pane_ids()):
            subs.append({"type": "pane.agent_status_changed", "pane_id": pane_id})
        return subs

    def refresh(self):
        """One authoritative read: snapshot, then the screens that need parsing."""
        self.store.apply_snapshot(self.client.snapshot())
        if self.read_screens:
            self._read_screens()

    def _read_screens(self):
        for tid, pane_id, revision in self.store.needs_screen_read():
            try:
                read = self.client.pane_read(pane_id, "detection")
            except HerdrError:
                continue                     # pane vanished between snapshot and read
            text = read.get("text", "")
            s = self.store.session(tid)
            if s is None:
                continue
            card = None
            idle_q = False
            if s.herdr_status == "blocked":
                parsed = prompt_parse.parse_prompt(text)
                card = parsed.to_dict() if parsed else None
            else:
                idle_q = prompt_parse.ends_in_question(text)
            self.store.set_screen(tid, revision, card, idle_q)

    def _session(self) -> bool:
        """One connection's life. Returns True if it ended cleanly (stop requested)."""
        self.store.set_server_info(self.client.ping())
        self.refresh()
        sub = self.client.subscribe(self._subscriptions())
        self.connect_count += 1
        try:
            self.refresh()                   # reconcile: events before this point were not replayed
            self._backoff = self.backoff_initial
            last_refresh = time.monotonic()
            dirty = False
            while not self._stop.is_set():
                event = sub.read_event(self.poll)
                now = time.monotonic()
                if event is not None:
                    self.events_seen += 1
                    name = event.get("event")
                    if isinstance(name, str):
                        action = self.store.apply_event(name, event.get("data") or {})
                        if action == "resubscribe":
                            self.refresh()
                            return False     # reconnect at once with the new pane in the list
                        if action == "refresh":
                            dirty = True
                if dirty and (event is None or now - last_refresh > 1.0) \
                        and now - last_refresh >= self.min_refresh_gap:
                    self.refresh()
                    last_refresh, dirty = time.monotonic(), False
                elif now - last_refresh >= self.snapshot_interval:
                    self.refresh()
                    last_refresh = time.monotonic()
            return True
        finally:
            sub.close()

    def _run(self):
        self._backoff = self.backoff_initial
        while not self._stop.is_set():
            wait = 0.0
            try:
                if self._session():
                    break
            except HerdrEventsLost as exc:
                self.store.events_lost_count += 1
                self.last_error = str(exc)     # still reachable; resnapshot and resubscribe
                wait = min(self.backoff_initial, 0.5)
            except HerdrError as exc:
                self.last_error = str(exc)     # herdr answered, so it is reachable
                wait = self._bump_backoff()
            except (HerdrConnectionError, OSError) as exc:
                self.last_error = str(exc)
                self.store.set_reachable(False)
                wait = self._bump_backoff()
            else:
                continue
            if self._stop.wait(wait):
                break

    def _bump_backoff(self) -> float:
        wait = self._backoff
        self._backoff = min(self._backoff * 2, self.backoff_max)
        return wait
