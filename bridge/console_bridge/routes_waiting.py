"""Waiting-item write routes (C4). Wired by `register_routes(router, runtime)`.

  POST /v1/waiting/<id>/answer   {answer, tell_session?: bool, expected_status?: "open"}
  POST /v1/waiting/<id>/seen     (no body; W3: first device to mark an item seen is recorded)

Devices only (role `device`); a request with an `Origin` header (a browser) is refused and
logged; the body must be `application/json`, at most 16 KiB, with no unknown keys. Everything
else is decided in `waiting_answer.WaitingAnswerer` (see that module and `docs/waiting-routes.md`).

There is no withdraw route: the plan lists `withdrawn` as a status but does not say who may
withdraw an item from the app, so withdrawing stays with the asking department (it edits its file).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading

from . import auth
from .audit import AuditError
from .readers import waiting as waiting_reader
from .waiting_answer import WaitingAnswerer, valid_id

ANSWER_MAX_BODY = 16 * 1024
_ALLOWED = {"answer", "tell_session", "expected_status"}


def _invalidate_cache(runtime):
    """Drop the runtime's cached waiting list so GET /v1/waiting shows the answer at once."""
    invalidate = getattr(runtime, "invalidate", None)
    if callable(invalidate):
        invalidate("waiting")
        return
    lock = getattr(runtime, "_cache_lock", None)
    cache = getattr(runtime, "_cache", None)
    if lock is None or not isinstance(cache, dict):
        return
    with lock:
        cache.pop("waiting", None)


SEEN_FILE = "waiting-seen.json"
SEEN_PRUNE_S = 30 * 86400


class SeenStore:
    """Who first marked each waiting item seen. Lives in the state folder, never in the
    waiting files (those belong to Coordinator). {"items": {id: {"seen_at": n, "seen_by": name}}}.
    Writes are atomic (tmp + rename) under a lock."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, dict):
                return {k: v for k, v in items.items() if isinstance(v, dict)
                        and isinstance(v.get("seen_at"), (int, float))
                        and not isinstance(v.get("seen_at"), bool)}
        except (OSError, ValueError):
            pass
        return {}

    def get(self, item_id):
        """(seen_at, seen_by) or (None, None)."""
        with self.lock:
            e = self._load().get(item_id)
        if not e:
            return None, None
        by = e.get("seen_by")
        return e["seen_at"], by if isinstance(by, str) else None

    def mark(self, item_id, device, now, live_ids=()):
        """Record the first sighting. Returns (already, seen_at, seen_by). Entries for items
        that no longer exist are dropped after 30 days. Raises OSError if the write fails."""
        with self.lock:
            items = self._load()
            if item_id in items:
                return True, items[item_id]["seen_at"], items[item_id].get("seen_by")
            items[item_id] = {"seen_at": now, "seen_by": device}
            live = set(live_ids) | {item_id}
            items = {k: v for k, v in items.items()
                     if k in live or now - v["seen_at"] <= SEEN_PRUNE_S}
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".waiting-seen.", dir=os.path.dirname(self.path) or ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"items": items}, f, sort_keys=True)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return False, now, device


_STORES = {}


def seen_store_for(runtime):
    """The one SeenStore for this runtime's state folder (GET /v1/waiting uses it too)."""
    path = os.path.join(runtime.state_dir, SEEN_FILE)
    store = _STORES.get(path)
    if store is None:
        store = _STORES.setdefault(path, SeenStore(path))
    return store


def waiting_extra_fields(item, store=None):
    """The W3 fields of a GET /v1/waiting item: recommended, seen_at, seen_by."""
    seen_at, seen_by = store.get(item.id) if store is not None else (None, None)
    return {"recommended": item.recommended, "seen_at": seen_at, "seen_by": seen_by}


def make_answerer(runtime) -> WaitingAnswerer:
    return WaitingAnswerer(runtime.waiting_dir, runtime.app.audit, runtime.config.server_id,
                           controller=getattr(runtime, "controller", None), clock=runtime.clock,
                           tz=getattr(runtime, "tz", None),
                           on_change=lambda: _invalidate_cache(runtime))


def register_routes(router, runtime, answerer: WaitingAnswerer = None) -> WaitingAnswerer:
    """Add the answer route to `router`. Returns the answerer (tests inspect it)."""
    answerer = answerer or make_answerer(runtime)

    def answer(ctx):
        touch = getattr(runtime, "touch", None)
        if touch is not None:
            touch(ctx.caller)
        if ctx.caller.role != auth.ROLE_DEVICE:
            return 403, {"error": "forbidden"}
        if ctx.headers.get("Origin") is not None:
            try:
                answerer.audit.append(dict(answerer._base(ctx.caller, ctx.params.get("id")),
                                           result="refused", code="browser_origin"))
            except Exception:
                return 503, {"error": "unavailable"}
            return 403, {"error": "forbidden"}
        ctype = (ctx.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return 415, {"error": "bad request", "field": "Content-Type"}
        try:
            length = int(ctx.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > ANSWER_MAX_BODY:
            return 413, {"error": "body too large"}
        body = ctx.body
        if not isinstance(body, dict):
            return 400, {"error": "bad request", "field": "body"}
        unknown = set(body) - _ALLOWED
        if unknown:
            return 400, {"error": "bad request", "field": sorted(unknown)[0]}
        return answerer.answer(ctx.caller, ctx.params.get("id"), body)

    store = seen_store_for(runtime)

    def seen(ctx):
        touch = getattr(runtime, "touch", None)
        if touch is not None:
            touch(ctx.caller)
        # Same gate as the alert ack: browsers can send simple cross-site POSTs.
        if ctx.headers.get("Origin") is not None:
            return 403, {"error": "forbidden"}
        item_id = ctx.params.get("id")
        if not valid_id(item_id):
            return 404, {"error": "refused", "code": "not_found", "message": "no such waiting item"}
        items, _ = waiting_reader.read_waiting(runtime.waiting_dir)
        if item_id not in {i.id for i in items}:
            return 404, {"error": "refused", "code": "not_found", "message": "no such waiting item"}
        with store.lock:
            seen_at, seen_by = store.get(item_id)
            if seen_at is not None:
                return 200, {"seen": True, "already": True, "seen_at": seen_at, "seen_by": seen_by}
            device = ctx.caller.device_name
            try:        # audit line first; if it cannot be written, do nothing
                runtime.app.audit.append({
                    "event": "waiting.seen", "action": "waiting_seen", "result": "seen",
                    "method": ctx.method, "path": "/v1/waiting/<id>/seen",
                    "peer": ctx.peer_ip, "server_id": runtime.config.server_id,
                    "device": device, "node": ctx.caller.node, "item": item_id})
                already, seen_at, seen_by = store.mark(item_id, device, runtime.now(),
                                                       live_ids=[i.id for i in items])
            except (AuditError, OSError):
                return 503, {"error": "unavailable"}
        _invalidate_cache(runtime)
        return 200, {"seen": True, "already": already, "seen_at": seen_at, "seen_by": seen_by}

    router.add("POST", "/v1/waiting/<id>/answer", answer)
    router.add("POST", "/v1/waiting/<id>/seen", seen)
    return answerer
