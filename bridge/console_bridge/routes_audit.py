"""Audit view routes (A1): `GET /v1/audit` and `GET /v1/audit/export`.

`register_routes(router, runtime)` is called by the wiring step. Devices only (a peer server is
already refused by the gate; this checks the role again). Read-only, except that every export
writes an `audit_export` line first; if that line cannot be written nothing is returned.

The router's handlers return JSON objects only, so a CSV export comes back as
{"format": "csv", "content": "<csv text>", ...}; the app saves `content` to a file.
"""
import sys

from . import audit_query as aq
from . import auth
from .audit import AuditError

FORBIDDEN = {"error": "forbidden"}


def _q(ctx, name):
    vals = ctx.query.get(name)
    return vals[0] if vals else None


def _filters(ctx):
    q = ctx.query
    return aq.Filters(
        device=q.get("device"), server=q.get("server"), department=q.get("department"),
        session=q.get("session"), action=q.get("action"), tier=q.get("tier"),
        result=q.get("result"), since=_q(ctx, "since") or None, until=_q(ctx, "until") or None)


def _bad(field):
    return 400, {"error": "bad request", "field": field}


def _int(ctx, name, default, lo, hi):
    raw = _q(ctx, name)
    if raw in (None, ""):
        return default
    try:
        n = int(raw)
    except ValueError:
        raise aq.QueryError(name)
    return max(lo, min(hi, n))


def register_routes(router, runtime):
    audit_dir = runtime.config.audit_dir

    def guarded(fn):
        def handler(ctx):
            if ctx.caller is None or ctx.caller.role != auth.ROLE_DEVICE:
                return 403, dict(FORBIDDEN)
            touch = getattr(runtime, "touch", None)
            if touch:
                touch(ctx.caller)
            try:
                return fn(ctx)
            except aq.QueryError as e:
                return _bad(e.field)
        return handler

    def list_audit(ctx):
        filters = _filters(ctx)
        limit = _int(ctx, "limit", aq.DEFAULT_PAGE, 1, aq.MAX_PAGE)
        page = aq.query(audit_dir, filters, limit=limit, cursor=_q(ctx, "cursor"))
        return 200, {"rows": page.rows, "count": len(page.rows), "next_cursor": page.next_cursor,
                     "malformed_skipped": page.malformed, "limit": limit,
                     "max_page": aq.MAX_PAGE, "filter": filters.describe(),
                     "server_id": runtime.config.server_id}

    def export_audit(ctx):
        fmt = _q(ctx, "format")
        if fmt not in ("csv", "json"):
            return _bad("format")
        filters = _filters(ctx)
        rows, truncated, malformed = aq.export_rows(audit_dir, filters)
        caller = ctx.caller
        rec = {"event": "audit_export", "action": "audit_export", "result": "ok",
               "server": runtime.config.server_id, "device": caller.device_name,
               "node": caller.node, "user": caller.user, "format": fmt,
               "filter": filters.describe(), "row_count": len(rows), "truncated": truncated}
        try:
            runtime.app.audit.append(rec)           # BEFORE any data leaves
        except (AuditError, OSError, Exception) as e:
            sys.stderr.write("console-bridge: audit_export line failed: %s\n" % type(e).__name__)
            return 503, {"error": "unavailable"}
        out = {"format": fmt, "row_count": len(rows), "truncated": truncated,
               "max_rows": aq.EXPORT_MAX_ROWS, "malformed_skipped": malformed,
               "filter": filters.describe(), "server_id": runtime.config.server_id}
        if fmt == "json":
            out["rows"] = rows
        else:
            out["content"] = aq.to_csv(rows)
            out["filename"] = "audit-%s.csv" % runtime.config.server_id
        return 200, out

    router.add("GET", "/v1/audit", guarded(list_audit))
    router.add("GET", "/v1/audit/export", guarded(export_audit))
