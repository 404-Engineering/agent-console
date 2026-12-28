"""Live streams over one WebSocket: state for everything, terminal bytes for open views.

Plan section 4 ("Two streams", "Reconnecting"). Read-only: there is no input of any kind.

Endpoint: `GET /v1/stream` (WebSocket upgrade, after the same `BridgeApp.authorize()` gate as
every request; devices only, never peers; a request carrying an `Origin` header (a browser)
is refused). The device is re-checked every `recheck_s` seconds; if it was removed from the
device list the socket is closed with 1008.

Stream protocol, version 1. Every server message is one JSON text message with `"v": 1` and
a `"type"`:

  snapshot       {"type":"snapshot","counter":N,"ts":T,"read_only":B,"server":{...},
                  "workspaces":[...],"sessions":[...]}
                 sent on connect and on `resnapshot`. `read_only` is the bridge's switch
                 (bridge.json, the same value as /v1/state's): it changes only at a bridge
                 restart, which drops every socket, so the reconnect's snapshot carries the new
                 value. `paused` is not in the snapshot (the stream hub cannot reach the runtime's
                 pause flag); read it from /v1/state.
                 sessions are model.Session.to_dict() with derived state filled in.
  changes        {"type":"changes","counter":N,"ts":T,"sessions":[changed...],
                  "removed":[terminal_id...], "server":{...}?, "workspaces":[...]?}
                 only what differs from the last message this socket got.
  heartbeat      {"type":"heartbeat","counter":N,"ts":T}   when nothing else was sent for
                 `heartbeat_s` seconds.
  pong           {"type":"pong","id":<the client's id or null>}
  stream_opened  {"type":"stream_opened","terminal_id":..,"cols":C,"rows":R,"mode":M}
  frame          {"type":"frame","terminal_id":..,"seq":S,"full":bool,"cols":C,"rows":R,
                  "mode":M,"encoding":"ansi","bytes":"<base64 VT bytes>"}
                 seq is the bridge's per-terminal sequence number (it keeps counting across
                 observer restarts). Apply a `full` frame, then the deltas that follow it in
                 seq order. On a gap, wait for the next `full` frame.
  resync         {"type":"resync","terminal_id":..}  frames were dropped for this socket
                 (it fell behind): discard the screen and wait for the next full frame.
  stream_mode    {"type":"stream_mode","terminal_id":..,"mode":M,"reason":..}
  stream_closed  {"type":"stream_closed","terminal_id":..,"reason":..}
  flow           {"type":"flow","id":..,"at":T,"from":node,"to":node,"kind":K,"source":S}
                 OPTIONAL (FL1): who-to-whom, never any text. Droppable, at most 20 a second.
  error          {"type":"error","code":..,"message":..,"op":..?,"terminal_id":..?}

M (mode) is "observe" (herdr terminal session observe, about 6 frames a second while the
pane is busy, nothing while it is idle) or "fallback" (pane.read source=visible format=ansi,
polled once a second, each change sent as a full frame).

Client ops (JSON text messages; anything else is an `error` and goes to the audit log):

  {"op":"open","terminal_id":..,"cols":C,"rows":R}   cols/rows are clamped to sane bounds
  {"op":"close","terminal_id":..}
  {"op":"ping","id":..}
  {"op":"resnapshot"}

Limits: at most MAX_STREAMS_PER_SOCKET open terminals per socket, MAX_OBSERVERS observer
processes in total. Observers are shared by every socket watching the same (terminal, size)
and stopped when the last watcher leaves. Per device (SR1 F12; the device is the caller's
device name, else its node): at most MAX_SOCKETS_PER_DEVICE stream sockets (an extra one gets an
`error` `too_many_sockets` and is closed with 1013), and at most MAX_OBSERVERS_PER_DEVICE
distinct observers watched by that device's sockets (`device_busy`), so one device cannot take
all MAX_OBSERVERS. Joining an observer the device already watches costs nothing.

Observer health: an observer that stays silent for `stall_s` seconds while the pane's
revision has moved (or that never sends its first frame) is stalled and restarted, as is one
that exits. After `max_failures` failures within `failure_window_s` that terminal switches to
the fallback for as long as it stays open.
"""

import base64
import collections
import json
import subprocess
import sys
import threading
import time
import types

from . import flow as flow_mod
from . import proc_safety
from . import websocket as ws_mod

V = 1
STREAM_PATH = "/v1/stream"

MAX_STREAMS_PER_SOCKET = 4
MAX_OBSERVERS = 12
MAX_SOCKETS_PER_DEVICE = 4
MAX_OBSERVERS_PER_DEVICE = 6
CLOSE_TRY_AGAIN = 1013                  # RFC 6455 "try again later": over the per-device cap
COLS_MIN, COLS_MAX = 20, 500
ROWS_MIN, ROWS_MAX = 5, 200
MAX_TERMINAL_ID = 128
MAX_FRAME_LINE = 4 * 1024 * 1024        # one NDJSON line from the observer
REPLAY_CACHE_MAX = 1024 * 1024          # cached full frame + deltas kept for late joiners
MAX_BAD_OPS = 20                        # refused ops before the socket is closed
MAX_AUDITED_BAD_OPS = 5

MODE_OBSERVE = "observe"
MODE_FALLBACK = "fallback"

ALLOWED_OPS = frozenset({"open", "close", "ping", "resnapshot"})
OBSERVE_ARGS = ("terminal", "session", "observe")   # never "control": read-only observer


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _int(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _msg(type_, **kw):
    d = {"v": V, "type": type_}
    d.update(kw)
    return d


def device_key(caller):
    """The per-device key for F12's caps: the device name, else the vpn node."""
    return getattr(caller, "device_name", None) or getattr(caller, "node", None)


def _dumps(obj):
    return json.dumps(obj, separators=(",", ":"))


class StreamError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Observers
# ---------------------------------------------------------------------------

class Watch:
    """One socket watching one observer."""

    __slots__ = ("observer", "sink", "awaiting_full", "device")

    def __init__(self, observer, sink, device=None):
        self.observer = observer
        self.sink = sink
        self.device = device           # device_key of the socket's caller (F12), or None
        self.awaiting_full = True      # nothing sent yet: needs a full frame first

    @property
    def terminal_id(self):
        return self.observer.terminal_id


class Observer:
    """One observer process (or fallback poller) for (terminal, cols, rows)."""

    def __init__(self, terminal_id, cols, rows):
        self.terminal_id = terminal_id
        self.cols = cols
        self.rows = rows
        self.watches = []
        self.mode = MODE_OBSERVE
        self.seq = 0
        self.gen = 0
        self.proc = None
        self.reader = None
        self.started_at = None
        self.last_frame_at = None
        self.revision_at_frame = None
        self.restart_at = None
        self.failures = collections.deque()
        self.restarts = 0
        self.full_requested = False
        self.last_full_restart = None
        # replay cache: [frame_msg, ...] beginning with a full frame
        self.cache = []
        self.cache_bytes = 0
        self.cache_valid = False
        # fallback
        self.next_poll = 0.0
        self.last_text = None
        self.closed = False

    @property
    def key(self):
        return (self.terminal_id, self.cols, self.rows)


class ObserverManager:
    """Runs and shares read-only observers. Thread-safe.

    herdr_cmd: argv prefix for herdr, e.g. ["/home/user/.local/bin/herdr"] (injectable for
    tests). client: a read-only HerdrClient (fallback pane.read). store: StateStore (terminal
    validation, pane ids, revisions).
    """

    def __init__(self, herdr_cmd, store, client, *, max_observers=MAX_OBSERVERS,
                 max_observers_per_device=MAX_OBSERVERS_PER_DEVICE,
                 stall_s=30.0, max_failures=3, failure_window_s=300.0,
                 restart_backoff=(1.0, 2.0, 4.0), poll_s=1.0, full_restart_gap_s=2.0,
                 tick=0.2, env=None, clock=time.monotonic):
        self.herdr_cmd = list(herdr_cmd)
        self.store = store
        self.client = client
        self.max_observers = max_observers
        self.max_observers_per_device = max_observers_per_device
        self.stall_s = stall_s
        self.max_failures = max_failures
        self.failure_window_s = failure_window_s
        self.restart_backoff = tuple(restart_backoff)
        self.poll_s = poll_s
        self.full_restart_gap_s = full_restart_gap_s
        self.tick = tick
        self.env = env
        self.clock = clock
        self._lock = threading.RLock()
        self._observers = {}            # key -> Observer
        self._stop = threading.Event()
        self._supervisor = None
        self._shut = False
        self.log = []                   # short event strings, for tests and diagnostics

    # -- public ------------------------------------------------------------
    def observer_count(self):
        with self._lock:
            return len(self._observers)

    def observers(self):
        with self._lock:
            return list(self._observers.values())

    def validate_terminal(self, terminal_id):
        if not isinstance(terminal_id, str) or not terminal_id or len(terminal_id) > MAX_TERMINAL_ID:
            raise StreamError("bad_request", "terminal_id must be a short string")
        s = self.store.session(terminal_id)
        if s is None:
            raise StreamError("unknown_terminal", "no such terminal")
        if s.exited:
            raise StreamError("terminal_gone", "terminal has exited")
        return s

    def device_observer_count(self, device):
        """Distinct observers watched by at least one socket of `device`."""
        with self._lock:
            return sum(1 for o in self._observers.values()
                       if any(w.device == device for w in o.watches))

    def watch(self, terminal_id, cols, rows, sink, device=None):
        """Start (or join) the observer for this terminal and size. Returns a Watch.

        `device`: the caller's device key; a device may watch at most
        `max_observers_per_device` distinct observers (`device_busy`). Raises StreamError for
        unknown terminals or when a limit is reached."""
        self.validate_terminal(terminal_id)
        cols, rows = clamp(cols, COLS_MIN, COLS_MAX), clamp(rows, ROWS_MIN, ROWS_MAX)
        # Deliveries under the lock only queue bytes on the socket (never block), and keep
        # the replay and the live frames in order for the new watcher.
        with self._lock:
            if self._shut:
                raise StreamError("unavailable", "shutting down")
            key = (terminal_id, cols, rows)
            obs = self._observers.get(key)
            if device is not None and not (obs is not None and
                                           any(w.device == device for w in obs.watches)):
                mine = sum(1 for o in self._observers.values()
                           if any(w.device == device for w in o.watches))
                if mine >= self.max_observers_per_device:
                    raise StreamError("device_busy", "this device already watches %d terminal "
                                      "views; close one first" % self.max_observers_per_device)
            if obs is None:
                if len(self._observers) >= self.max_observers:
                    raise StreamError("server_busy", "too many terminal streams open")
                obs = Observer(terminal_id, cols, rows)
                self._observers[key] = obs
                self._start_proc(obs)
                self._ensure_supervisor()
            w = Watch(obs, sink, device)
            obs.watches.append(w)
            sink.deliver(w, _msg("stream_opened", terminal_id=terminal_id, cols=cols,
                                 rows=rows, mode=obs.mode), False)
            if obs.cache_valid:
                self._replay(w, list(obs.cache))
            elif obs.mode == MODE_OBSERVE and obs.seq > 0:
                obs.full_requested = True
            elif obs.mode == MODE_FALLBACK:
                obs.next_poll = 0.0
        return w

    def unwatch(self, watch, reason=None):
        """Stop watching. Stops the observer when this was the last watcher."""
        stop = None
        with self._lock:
            obs = watch.observer
            if watch in obs.watches:
                obs.watches.remove(watch)
            if not obs.watches and self._observers.get(obs.key) is obs:
                del self._observers[obs.key]
                obs.closed = True
                stop = obs
        if stop is not None:
            self._stop_proc(stop)
            self.log.append("stopped %s" % (stop.terminal_id,))

    def request_full(self, watch):
        """The socket behind `watch` fell behind: get it a full frame."""
        with self._lock:
            watch.awaiting_full = True
            obs = watch.observer
            if obs.cache_valid:
                self._replay(watch, list(obs.cache))
            elif obs.mode == MODE_OBSERVE:
                obs.full_requested = True
            else:
                obs.next_poll = 0.0

    def shutdown(self, timeout=5.0):
        with self._lock:
            self._shut = True
            obs_list = list(self._observers.values())
            self._observers.clear()
        self._stop.set()
        for obs in obs_list:
            obs.closed = True
            self._stop_proc(obs)
        if self._supervisor is not None:
            self._supervisor.join(timeout)

    # -- process control -----------------------------------------------------
    def _argv(self, obs):
        return self.herdr_cmd + list(OBSERVE_ARGS) + [
            obs.terminal_id, "--cols", str(obs.cols), "--rows", str(obs.rows)]

    def _start_proc(self, obs):
        """Start the observer process. Caller holds the lock."""
        obs.gen += 1
        obs.restart_at = None
        obs.full_requested = False
        obs.started_at = self.clock()
        obs.last_frame_at = None
        obs.cache, obs.cache_bytes, obs.cache_valid = [], 0, False
        s = self.store.session(obs.terminal_id)
        obs.revision_at_frame = s.revision if s else None
        try:
            proc = subprocess.Popen(self._argv(obs), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    close_fds=True, start_new_session=True, env=self.env)
        except OSError as e:
            obs.proc = None
            self.log.append("spawn failed %s: %s" % (obs.terminal_id, type(e).__name__))
            self._failure(obs, "spawn failed")
            return
        obs.proc = proc
        gen = obs.gen
        t = threading.Thread(target=self._read_loop, args=(obs, proc, gen),
                             name="b3-observe-%s" % obs.terminal_id[:24], daemon=True)
        obs.reader = t
        t.start()
        self.log.append("started %s gen %d" % (obs.terminal_id, gen))

    def _stop_proc(self, obs):
        """Stop the process (not holding the lock) and join its reader."""
        with self._lock:
            proc, reader = obs.proc, obs.reader
            obs.proc, obs.reader = None, None
            obs.gen += 1                   # the old reader's lines are now ignored
        _terminate(proc)
        if reader is not None and reader is not threading.current_thread():
            reader.join(3.0)

    def _read_loop(self, obs, proc, gen):
        reason = "exited"
        try:
            while True:
                line = proc.stdout.readline(MAX_FRAME_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_FRAME_LINE:
                    reason = "frame too large"
                    break
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    reason = "bad output"
                    break
                if not isinstance(rec, dict):
                    reason = "bad output"
                    break
                if not self._on_record(obs, gen, rec):
                    return
        except (OSError, ValueError):
            reason = "read error"
        self._on_exit(obs, gen, proc, reason)

    def _on_record(self, obs, gen, rec):
        """Handle one observer record. Returns False when the reader should stop."""
        typ = rec.get("type")
        if typ == "terminal.closed":
            self._end_observer(obs, gen, "terminal closed")
            return False
        if typ != "terminal.frame":
            return True                    # unknown record types are ignored
        data = rec.get("bytes")
        if not isinstance(data, str):
            return True
        full = rec.get("full") is True
        deliver = []
        with self._lock:
            if gen != obs.gen or obs.closed:
                return False
            now = self.clock()
            obs.seq += 1
            obs.last_frame_at = now
            s = self.store.session(obs.terminal_id)
            obs.revision_at_frame = s.revision if s else None
            msg = _msg("frame", terminal_id=obs.terminal_id, seq=obs.seq, full=full,
                       cols=obs.cols, rows=obs.rows, mode=MODE_OBSERVE,
                       encoding=rec.get("encoding") or "ansi", bytes=data)
            self._cache_add(obs, msg, full, len(data))
            for w in obs.watches:
                if w.awaiting_full and not full:
                    continue
                deliver.append(w)
            self._deliver_frame(deliver, msg)
        return True

    def _cache_add(self, obs, msg, full, size):
        if full:
            obs.cache, obs.cache_bytes, obs.cache_valid = [msg], size, True
        elif obs.cache_valid:
            if obs.cache_bytes + size > REPLAY_CACHE_MAX:
                obs.cache, obs.cache_bytes, obs.cache_valid = [], 0, False
            else:
                obs.cache.append(msg)
                obs.cache_bytes += size

    def _deliver_frame(self, watches, msg):
        for w in watches:
            ok = w.sink.deliver(w, msg, True)
            if ok:
                if msg["full"]:
                    w.awaiting_full = False
            else:
                self._fell_behind(w)

    def _fell_behind(self, w):
        first = not w.awaiting_full
        with self._lock:
            w.awaiting_full = True
            obs = w.observer
            if obs.mode == MODE_OBSERVE:
                obs.full_requested = True
            else:
                obs.next_poll = 0.0
        if first:
            w.sink.deliver(w, _msg("resync", terminal_id=w.terminal_id), False)

    def _replay(self, w, frames):
        for msg in frames:
            ok = w.sink.deliver(w, msg, True)
            if not ok:
                self._fell_behind(w)
                return
            if msg["full"]:
                w.awaiting_full = False

    def _on_exit(self, obs, gen, proc, reason):
        _terminate(proc)
        with self._lock:
            if gen != obs.gen or obs.closed:
                return
            obs.proc, obs.reader = None, None
            self._failure(obs, reason)

    def _end_observer(self, obs, gen, reason):
        """The terminal went away: close every watcher's stream and drop the observer."""
        with self._lock:
            if gen is not None and gen != obs.gen:
                return
            if obs.closed:
                return
            obs.closed = True
            if self._observers.get(obs.key) is obs:
                del self._observers[obs.key]
            watches, obs.watches = list(obs.watches), []
        self._stop_proc(obs)
        self.log.append("ended %s: %s" % (obs.terminal_id, reason))
        for w in watches:
            w.sink.ended(w, reason)

    def _failure(self, obs, reason):
        """Caller holds the lock. Restart with backoff, or switch to the fallback."""
        now = self.clock()
        obs.failures.append(now)
        while obs.failures and now - obs.failures[0] > self.failure_window_s:
            obs.failures.popleft()
        self.log.append("failure %s: %s" % (obs.terminal_id, reason))
        if len(obs.failures) >= self.max_failures:
            obs.mode = MODE_FALLBACK
            obs.next_poll = 0.0
            obs.last_text = None
            obs.cache, obs.cache_bytes, obs.cache_valid = [], 0, False
            obs.restart_at = None
            for w in obs.watches:
                w.awaiting_full = True
            watches = list(obs.watches)
            self.log.append("fallback %s" % obs.terminal_id)
            msg = _msg("stream_mode", terminal_id=obs.terminal_id, mode=MODE_FALLBACK,
                       reason="observer failed %d times: %s" % (len(obs.failures), reason))
            for w in watches:
                w.sink.deliver(w, msg, False)
            return
        n = len(obs.failures) - 1
        backoff = self.restart_backoff[min(n, len(self.restart_backoff) - 1)] if self.restart_backoff else 0
        obs.restart_at = now + backoff
        obs.restarts += 1

    # -- supervisor ------------------------------------------------------------
    def _ensure_supervisor(self):
        if self._supervisor is None or not self._supervisor.is_alive():
            self._stop.clear()
            self._supervisor = threading.Thread(target=self._supervise, name="b3-observers",
                                                daemon=True)
            self._supervisor.start()

    def _supervise(self):
        while not self._stop.wait(self.tick):
            try:
                self._supervise_once()
            except Exception as e:  # keep supervising; note what happened
                self.log.append("supervisor error: %s" % type(e).__name__)

    def _supervise_once(self):
        now = self.clock()
        polls, stalled, gone, restarts = [], [], [], []
        with self._lock:
            for obs in list(self._observers.values()):
                s = self.store.session(obs.terminal_id)
                if s is None or s.exited:
                    gone.append(obs)
                    continue
                if obs.mode == MODE_FALLBACK:
                    if now >= obs.next_poll:
                        obs.next_poll = now + self.poll_s
                        polls.append((obs, s.pane_id))
                    continue
                if obs.proc is None:
                    if obs.restart_at is not None and now >= obs.restart_at:
                        restarts.append(obs)
                    continue
                since = obs.last_frame_at if obs.last_frame_at is not None else obs.started_at
                if now - since > self.stall_s and (
                        obs.last_frame_at is None or s.revision != obs.revision_at_frame):
                    stalled.append(obs)
                    continue
                if obs.full_requested and (obs.last_full_restart is None or
                                           now - obs.last_full_restart >= self.full_restart_gap_s):
                    obs.last_full_restart = now
                    restarts.append(obs)
        for obs in gone:
            self._end_observer(obs, None, "terminal gone")
        for obs in stalled:
            self._stop_proc(obs)
            with self._lock:
                if not obs.closed:
                    self._failure(obs, "stalled")
        for obs in restarts:
            if obs.proc is not None:
                self._stop_proc(obs)
            with self._lock:
                if not obs.closed and obs.mode == MODE_OBSERVE:
                    self._start_proc(obs)
        for obs, pane_id in polls:
            self._poll(obs, pane_id)

    def _poll(self, obs, pane_id):
        try:
            read = self.client.pane_read(pane_id, "visible", fmt="ansi")
            text = read.get("text", "")
        except Exception as e:
            self.log.append("poll failed %s: %s" % (obs.terminal_id, type(e).__name__))
            return
        if not isinstance(text, str):
            return
        with self._lock:
            if obs.closed:
                return
            need = [w for w in obs.watches if w.awaiting_full]
            if text == obs.last_text and not need:
                return
            targets = list(obs.watches) if text != obs.last_text else need
            obs.last_text = text
            obs.seq += 1
            vt = "\x1b[H\x1b[2J" + text.replace("\r\n", "\n").replace("\n", "\r\n")
            data = base64.b64encode(vt.encode("utf-8")).decode("ascii")
            msg = _msg("frame", terminal_id=obs.terminal_id, seq=obs.seq, full=True,
                       cols=obs.cols, rows=obs.rows, mode=MODE_FALLBACK, encoding="ansi",
                       bytes=data)
            self._deliver_frame(targets, msg)


def _terminate(proc):
    """Stop an observer: SIGTERM its process group, SIGKILL after 2 s, then reap it. Every
    signal goes through `proc_safety.kill_child_group` (FX0), which refuses anything that is not
    our own unreaped child leading its own group."""
    if proc is None:
        return
    proc_safety.stop_child(proc, grace=2.0)
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# One socket
# ---------------------------------------------------------------------------

def _compare_key(d):
    return {k: v for k, v in d.items() if k != "stale_age_s"}


class StreamSession:
    """The protocol for one WebSocket: state stream, terminal streams, device re-check."""

    def __init__(self, hub, ws, caller, client_address):
        self.hub = hub
        self.ws = ws
        self.caller = caller
        self.client_address = client_address
        self.watches = {}              # terminal_id -> Watch
        self._lock = threading.Lock()
        self.bad_ops = 0
        self.refused = None            # a code when over the per-device socket cap (F12)
        self.last_counter = None
        self.sent = {}                 # terminal_id -> compare dict
        self.sent_server = None
        self.sent_workspaces = None
        self.last_derive = 0.0
        self.last_sent_at = 0.0
        now = hub.clock()
        self.last_recheck = now
        # FL1: optional flow events; start at "now" (no replay, GET /v1/flow backfills)
        self.flow_seq = hub.flow.seq if getattr(hub, "flow", None) is not None else 0
        self.flow_rate = flow_mod.RateWindow()

    # -- sink for ObserverManager --------------------------------------------------
    def deliver(self, watch, msg, droppable):
        if self.ws.closed:
            return True                # going away: drop quietly, don't trigger a resync
        ok = self.ws.send_text(_dumps(msg), droppable=droppable)
        if ok:
            self.last_sent_at = self.hub.clock()
        return ok

    def ended(self, watch, reason):
        with self._lock:
            if self.watches.get(watch.terminal_id) is watch:
                del self.watches[watch.terminal_id]
        self.send(_msg("stream_closed", terminal_id=watch.terminal_id, reason=reason))

    # -- sending -----------------------------------------------------------------------
    def send(self, msg):
        ok = self.ws.send_text(_dumps(msg))
        if ok:
            self.last_sent_at = self.hub.clock()
        return ok

    def error(self, code, message, **kw):
        self.send(_msg("error", code=code, message=message, **kw))

    # -- state stream ----------------------------------------------------------------
    def _derived(self):
        store = self.hub.store
        sessions = [s.to_dict() for s in self.hub.derive()]
        return (store.counter, store.server.to_dict(),
                [w.to_dict() for w in store.workspaces()], sessions)

    def send_snapshot(self):
        counter, server, workspaces, sessions = self._derived()
        self.last_counter = counter
        self.sent = {s["terminal_id"]: _compare_key(s) for s in sessions}
        self.sent_server = _compare_key(server)
        self.sent_workspaces = workspaces
        self.last_derive = self.hub.clock()
        # RW1: the same value /v1/state gives (app.py sets its read_only from this config).
        # Fails closed: no config or no value means read-only.
        config = getattr(self.hub.app, "config", None)
        read_only = bool(getattr(config, "read_only", True))
        self.send(_msg("snapshot", counter=counter, ts=time.time(), read_only=read_only,
                       server=server, workspaces=workspaces, sessions=sessions))

    def send_changes(self, now):
        counter, server, workspaces, sessions = self._derived()
        self.last_derive = now
        changed, seen = [], set()
        for s in sessions:
            tid = s["terminal_id"]
            seen.add(tid)
            ck = _compare_key(s)
            if self.sent.get(tid) != ck:
                changed.append(s)
                self.sent[tid] = ck
        removed = [tid for tid in list(self.sent) if tid not in seen]
        for tid in removed:
            del self.sent[tid]
        msg = _msg("changes", counter=counter, ts=time.time(), sessions=changed, removed=removed)
        if _compare_key(server) != self.sent_server:
            msg["server"] = server
            self.sent_server = _compare_key(server)
        if workspaces != self.sent_workspaces:
            msg["workspaces"] = workspaces
            self.sent_workspaces = workspaces
        self.last_counter = counter
        if changed or removed or "server" in msg or "workspaces" in msg:
            self.send(msg)

    # -- I/O-thread callbacks ------------------------------------------------------------
    def on_tick(self, now):
        if self.refused:
            return
        hub = self.hub
        if now - self.last_recheck >= hub.recheck_s:
            self.last_recheck = now
            if not self.recheck():
                return
        counter = hub.store.counter
        if counter != self.last_counter or now - self.last_derive >= hub.derive_every_s:
            self.send_changes(now)
        self.send_flow(now)
        if now - self.last_sent_at >= hub.heartbeat_s:
            self.send(_msg("heartbeat", counter=counter, ts=time.time()))

    def send_flow(self, now):
        """Send new flow events. Droppable (dropped first under backpressure) and at most
        `flow_mod.MAX_PER_SECOND` a second; an event that is not sent is not retried."""
        flow = getattr(self.hub, "flow", None)
        if flow is None or self.ws.closed:
            return
        events, self.flow_seq = flow.since_seq(self.flow_seq)
        for ev in events:
            if not self.flow_rate.allow(now):
                break
            msg = dict(ev)
            msg["v"] = V
            if self.ws.send_text(_dumps(msg), droppable=True):
                self.last_sent_at = self.hub.clock()

    def recheck(self):
        """Same decision as at upgrade time. Closes the socket if no longer allowed."""
        fake = types.SimpleNamespace(client_address=self.client_address, command="GET",
                                     path=STREAM_PATH)
        outcome = self.hub.app.authorize(fake, STREAM_PATH)
        if outcome.allowed and outcome.caller.role == "device":
            return True
        self.hub.audit(self, "stream.revoked", reason=outcome.reason or "not a device")
        self.ws.close(ws_mod.CLOSE_POLICY, "forbidden")
        return False

    def on_message(self, opcode, payload):
        if self.refused:
            return
        if opcode != ws_mod.OP_TEXT:
            return self.refuse("bad_op", "only JSON text messages are accepted", op=None)
        try:
            req = json.loads(payload.decode("utf-8"))
        except ValueError:
            return self.refuse("bad_op", "not JSON", op=None)
        if not isinstance(req, dict):
            return self.refuse("bad_op", "not a JSON object", op=None)
        op = req.get("op")
        if op not in ALLOWED_OPS:
            shown = op if isinstance(op, str) else None
            return self.refuse("unknown_op", "op not allowed (read-only stream)",
                               op=shown[:40] if shown else None)
        if op == "ping":
            rid = req.get("id")
            if not isinstance(rid, (str, int)) or isinstance(rid, bool):
                rid = None
            elif isinstance(rid, str):
                rid = rid[:64]
            self.send(_msg("pong", id=rid))
        elif op == "resnapshot":
            self.send_snapshot()
        elif op == "open":
            self.op_open(req)
        elif op == "close":
            self.op_close(req)

    def refuse(self, code, message, op=None):
        self.bad_ops += 1
        if self.bad_ops <= MAX_AUDITED_BAD_OPS:
            self.hub.audit(self, "stream.refused_op", reason=code, op=op)
        self.error(code, message, op=op)
        if self.bad_ops >= MAX_BAD_OPS:
            self.ws.close(ws_mod.CLOSE_POLICY, "too many refused ops")

    def op_open(self, req):
        tid = req.get("terminal_id")
        cols, rows = _int(req.get("cols")), _int(req.get("rows"))
        if not isinstance(tid, str) or not tid or len(tid) > MAX_TERMINAL_ID:
            return self.error("bad_request", "terminal_id must be a short string", op="open")
        if cols is None or rows is None:
            return self.error("bad_request", "cols and rows must be integers", op="open",
                              terminal_id=tid)
        cols, rows = clamp(cols, COLS_MIN, COLS_MAX), clamp(rows, ROWS_MIN, ROWS_MAX)
        with self._lock:
            old = self.watches.get(tid)
            count = len(self.watches)
        if old is not None:
            # Re-open: same size replays a full frame; another size switches observers.
            self.hub.observers.unwatch(old)
            with self._lock:
                self.watches.pop(tid, None)
        elif count >= MAX_STREAMS_PER_SOCKET:
            return self.error("too_many_streams", "at most %d terminals per connection"
                              % MAX_STREAMS_PER_SOCKET, op="open", terminal_id=tid)
        try:
            self.hub.audit_strict(self, "stream.open", terminal_id=tid, cols=cols, rows=rows)
        except Exception:
            return self.error("unavailable", "audit log unavailable", op="open", terminal_id=tid)
        try:
            w = self.hub.observers.watch(tid, cols, rows, self, device=device_key(self.caller))
        except StreamError as e:
            return self.error(e.code, e.message, op="open", terminal_id=tid)
        with self._lock:
            self.watches[tid] = w

    def op_close(self, req):
        tid = req.get("terminal_id")
        with self._lock:
            w = self.watches.pop(tid, None) if isinstance(tid, str) else None
        if w is None:
            return self.error("not_open", "that terminal is not open", op="close")
        self.hub.observers.unwatch(w)
        self.send(_msg("stream_closed", terminal_id=tid, reason="closed by client"))

    def cleanup(self):
        with self._lock:
            watches, self.watches = list(self.watches.values()), {}
        for w in watches:
            self.hub.observers.unwatch(w)


# ---------------------------------------------------------------------------
# The hub: all sockets of one bridge
# ---------------------------------------------------------------------------

class StreamHub:
    """Owns the stream sockets of one bridge. Install with `install(app, hub)`.

    derive: callable returning derived sessions (default `store.derive_all()`), so later
    steps can pass departments, waiting items and stall limits.
    """

    def __init__(self, app, store, observers, *, derive=None, recheck_s=60.0,
                 heartbeat_s=15.0, derive_every_s=5.0, ws_options=None, clock=time.monotonic,
                 max_sockets_per_device=MAX_SOCKETS_PER_DEVICE, flow=None):
        self.flow = flow                # FL1: a flow.FlowTracker, or None
        self.app = app
        self.store = store
        self.observers = observers
        self.derive = derive or store.derive_all
        self.recheck_s = recheck_s
        self.heartbeat_s = heartbeat_s
        self.derive_every_s = derive_every_s
        self.ws_options = dict(ws_options or {})
        self.clock = clock
        self.max_sockets_per_device = max_sockets_per_device
        self._lock = threading.Lock()
        self._sessions = set()
        self._idle = threading.Condition(self._lock)
        self.accepting = True

    def session_count(self):
        with self._lock:
            return len(self._sessions)

    def device_session_count(self, device):
        with self._lock:
            return sum(1 for s in self._sessions
                       if not s.refused and device_key(s.caller) == device)

    def _record(self, session, event, **kw):
        c = session.caller
        rec = {"event": event, "peer": session.client_address[0], "path": STREAM_PATH,
               "server_id": self.app.config.server_id, "device": c.device_name,
               "node": c.node, "node_name": c.node_name, "user": c.user}
        rec.update(kw)
        return rec

    def audit_strict(self, session, event, **kw):
        self.app.audit.append(self._record(session, event, **kw))

    def audit(self, session, event, **kw):
        try:
            self.audit_strict(session, event, **kw)
        except Exception as e:
            sys.stderr.write("console-bridge: audit write failed: %s\n" % e)

    def serve(self, sock, caller, client_address, initial=b""):
        """Run one upgraded connection until it ends (called in the request thread)."""
        ws = ws_mod.WebSocket(sock, initial=initial, **self.ws_options)
        session = StreamSession(self, ws, caller, client_address)
        dev = device_key(caller)
        with self._lock:
            if not self.accepting:
                ws.close(ws_mod.CLOSE_GOING_AWAY, "shutting down")
            elif sum(1 for s in self._sessions if not s.refused and
                     device_key(s.caller) == dev) >= self.max_sockets_per_device:
                session.refused = "too_many_sockets"     # counted check and add: one lock
            self._sessions.add(session)
        if session.refused:
            session.error("too_many_sockets", "at most %d stream connections per device"
                          % self.max_sockets_per_device)
            ws.close(CLOSE_TRY_AGAIN, "too many sockets for this device")
            self.audit(session, "stream.refused", reason=session.refused)
        try:
            if not session.refused:
                session.send_snapshot()
            code, reason = ws.run(session.on_message, session.on_tick)
        finally:
            session.cleanup()
            with self._lock:
                self._sessions.discard(session)
                self._idle.notify_all()
        self.audit(session, "stream.closed", code=code, reason=reason or None)
        return code, reason

    def shutdown(self, timeout=5.0):
        """Close every socket (1001), wait for them to end, stop every observer."""
        with self._lock:
            self.accepting = False
            sessions = list(self._sessions)
        for s in sessions:
            s.ws.close(ws_mod.CLOSE_GOING_AWAY, "shutting down")
        end = time.monotonic() + timeout
        with self._lock:
            while self._sessions:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._idle.wait(left)
        self.observers.shutdown()


def install(app, hub):
    """Enable `GET /v1/stream` on a BridgeApp."""
    app.stream = hub
    return hub
