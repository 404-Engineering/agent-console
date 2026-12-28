"""A fake herdr server on a temporary Unix socket, for tests. Never the real socket."""

import copy
import json
import os
import socket
import tempfile
import threading
import time


class FakeHerdr:
    def __init__(self, snapshot, screens=None):
        self.dir = tempfile.mkdtemp(prefix="fh")
        self.path = os.path.join(self.dir, "h.sock")
        self.snapshot = copy.deepcopy(snapshot)
        self.screens = dict(screens or {})
        self.requests = []                 # (method, params)
        self.subscribers = []              # (conn, req_id)
        self.silent_methods = set()        # never answered (timeout tests)
        self.noise_before_reply = False    # send a line with another id first
        self.subscribe_errors = []         # error codes to answer the next subscribes with
        self._lock = threading.Lock()
        self._srv = None
        self._stop = False
        self._conns = []
        self.start()

    # -- server -----------------------------------------------------------
    def start(self):
        if os.path.exists(self.path):
            os.unlink(self.path)
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(16)
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        srv = self._srv
        while not self._stop:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def kill(self):
        """Stop listening and drop every connection (a herdr crash)."""
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass
        for c in list(self._conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        self._conns = []
        self.subscribers = []
        if os.path.exists(self.path):
            os.unlink(self.path)

    close = kill

    def _send(self, conn, obj):
        try:
            conn.sendall((json.dumps(obj) + "\n").encode())
        except OSError:
            pass

    def _serve(self, conn):
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        self._handle(conn, json.loads(line))
        except OSError:
            return

    def _handle(self, conn, req):
        method, params, rid = req["method"], req.get("params", {}), req["id"]
        with self._lock:
            self.requests.append((method, params))
            snap = copy.deepcopy(self.snapshot)
        if method in self.silent_methods:
            return
        if self.noise_before_reply:
            self._send(conn, {"id": "someone-else", "result": {"type": "ok"}})
        if method == "ping":
            res = {"type": "pong", "version": "0.9.5", "protocol": 22,
                   "capabilities": {"surface_interest": True, "health_check": True}}
        elif method == "session.snapshot":
            res = {"type": "session_snapshot", "snapshot": snap}
        elif method == "agent.list":
            res = {"type": "agent_list", "agents": snap["agents"]}
        elif method == "pane.list":
            res = {"type": "pane_list", "panes": snap["panes"]}
        elif method == "pane.read":
            pid = params["pane_id"]
            if pid not in self.screens:
                self._send(conn, {"id": rid, "error": {"code": "pane_not_found", "message": pid}})
                return
            res = {"type": "pane_read", "read": {
                "pane_id": pid, "workspace_id": "w", "tab_id": "t", "source": params["source"],
                "format": params.get("format", "text"), "text": self.screens[pid], "revision": 1,
                "truncated": False}}
        elif method == "pane.process_info":
            res = {"type": "pane_process_info", "process_info": {
                "pane_id": params["pane_id"], "shell_pid": 123, "tty": "/dev/pts/9", "foreground_processes": []}}
        elif method == "events.subscribe":
            if self.subscribe_errors:
                code = self.subscribe_errors.pop(0)
                self._send(conn, {"id": rid, "error": {"code": code, "message": "fake"}})
                return
            self._send(conn, {"id": rid, "result": {"type": "subscription_started"}})
            with self._lock:
                self.subscribers.append((conn, rid))
            return
        else:
            self._send(conn, {"id": rid, "error": {"code": "unknown_method", "message": method}})
            return
        self._send(conn, {"id": rid, "result": res})

    # -- controls for tests ---------------------------------------------------
    def methods(self):
        with self._lock:
            return [m for m, _ in self.requests]

    def subscription_params(self):
        with self._lock:
            return [p for m, p in self.requests if m == "events.subscribe"]

    def push(self, name, data):
        with self._lock:
            subs = list(self.subscribers)
        for conn, _ in subs:
            self._send(conn, {"event": name, "data": data})

    def send_events_lost(self):
        with self._lock:
            subs, self.subscribers = list(self.subscribers), []
        for conn, rid in subs:
            self._send(conn, {"id": rid, "error": {"code": "events_lost", "message": "fell behind"}})
            try:
                conn.close()
            except OSError:
                pass

    def drop_subscribers(self):
        with self._lock:
            subs, self.subscribers = list(self.subscribers), []
        for conn, _ in subs:
            try:
                conn.shutdown(socket.SHUT_RDWR)
                conn.close()
            except OSError:
                pass

    def wait_for(self, predicate, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.02)
        return False
