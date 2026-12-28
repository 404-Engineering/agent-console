"""Lifecycle routes (C3). Reference: bridge/docs/lifecycle-routes.md.

    POST /v1/departments/<id>/start      body {}   -> 202 pending (Tier 3 / 3T)
    POST /v1/departments/<id>/stop       body {}   -> 202 pending (Tier 3 / 3T)
    POST /v1/sessions/<terminal_id>/stop body {}   -> 202 pending (Tier 2 / 3T)

Confirm with C1's `POST /v1/confirm {id, hash, typed_name}`; open ones show in `GET /v1/pending`.
The request names only the department or terminal and the verb: the body must be an empty JSON
object, so there is nothing to interpolate. Devices only; `Origin` (browsers) refused and
audited; `Content-Type: application/json` required; body capped.

Call `register_routes(router, runtime)` once, after `control.install` (app.py does not call it
yet: wiring is the PM's step).
"""
from __future__ import annotations

from . import auth
from .lifecycle import START, STOP, Lifecycle, subprocess_runner

LIFECYCLE_MAX_BODY = 1024


def register_routes(router, runtime, *, runner=None, home=None, push_async=True):
    controller = runtime.controller
    lc = Lifecycle(controller, runtime.config.server_id, runtime.departments,
                   runtime.config.agents_root, runtime.pause_flag_path, runtime.notifier,
                   runner=runner or subprocess_runner, clock=runtime.clock, home=home,
                   push_async=push_async)
    runtime.lifecycle = lc

    def guard(kind, fn):
        def handler(ctx):
            runtime.touch(ctx.caller)
            if ctx.caller.role != auth.ROLE_DEVICE:
                return 403, {"error": "forbidden"}
            if ctx.headers.get("Origin") is not None:
                try:
                    controller.audit.append({"event": "lifecycle", "action": kind,
                                             "server": runtime.config.server_id,
                                             "device": ctx.caller.device_name,
                                             "node": ctx.caller.node, "user": ctx.caller.user,
                                             "result": "refused", "code": "browser_origin"})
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
            if length < 0 or length > LIFECYCLE_MAX_BODY:
                return 413, {"error": "body too large"}
            body = ctx.body
            if not isinstance(body, dict):
                return 400, {"error": "bad request", "field": "body"}
            if body:
                return 400, {"error": "bad request", "field": sorted(body)[0]}
            return fn(ctx)
        return handler

    router.add("POST", "/v1/departments/<id>/start",
               guard("department_start",
                     lambda ctx: lc.request_department(ctx.caller, ctx.params.get("id"), START)))
    router.add("POST", "/v1/departments/<id>/stop",
               guard("department_stop",
                     lambda ctx: lc.request_department(ctx.caller, ctx.params.get("id"), STOP)))
    router.add("POST", "/v1/sessions/<terminal_id>/stop",
               guard("session_stop",
                     lambda ctx: lc.request_session_stop(ctx.caller, ctx.params.get("terminal_id"))))
    return lc
