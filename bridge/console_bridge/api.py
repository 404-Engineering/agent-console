"""The /v1 read API (AP1). Every route sits behind BridgeApp.authorize(); none sends input to herdr.

`install(runtime)` registers the routes on `runtime.app.router`. Handlers are small: they ask the
Runtime (app.py) for data and shape it as JSON. The one write here is `POST /v1/alerts/<id>/ack`,
registered only when the bridge is not read-only (AP2). Search and transcript reads (X1, wired by
AP2) are Tier 0 / Tier 1 reads: a search logs only an aggregate count per device and day, opening
a transcript writes a `transcript_open` audit line first.

Conventions (see bridge/API.md for the full reference):
  * JSON objects only. Lists are wrapped, e.g. {"alerts": [...], "total": n}.
  * Times are epoch seconds (float) except Kanban cards, whose times are ISO 8601 UTC strings.
  * Errors: {"error": "<short text>"}; 400 adds "field". Refusals are always {"error":"forbidden"}.
"""
from __future__ import annotations

import urllib.parse

from . import search as search_mod
from . import state as state_mod
from . import usage_history as usage_history_mod
from .audit import AuditError
from .routes_waiting import seen_store_for, waiting_extra_fields
from .secret_filter import looks_secret
from .waiting_answer import parse_bool
from .server import VERSION

MAX_PAGE = 200
DEFAULT_PAGE = 100
JOURNAL_PAGE = 60
JOURNAL_MAX_PAGE = 400
WAITING_BODY_MAX = 4000
PENDING_DETAIL = "due, within grace"
FIRES_SHOWN = 10                  # plan section 10: the last ten fires

ALERT_ID_SEP = ":"


class BadRequest(Exception):
    def __init__(self, field):
        super().__init__(field)
        self.field = field


def _bad(field):
    return 400, {"error": "bad request", "field": field}


# ---------------------------------------------------------------- query helpers
def _q(ctx, name):
    vals = ctx.query.get(name)
    if not vals:
        return None
    return vals[0]


def _flag(ctx, name, default=False):
    v = _q(ctx, name)
    if v is None or v == "":
        return default
    if v in ("1", "true"):
        return True
    if v in ("0", "false"):
        return False
    raise BadRequest(name)


def _int(ctx, name, default, lo, hi):
    v = _q(ctx, name)
    if v is None or v == "":
        return default
    try:
        n = int(v)
    except ValueError:
        raise BadRequest(name)
    if n < lo or n > hi:
        raise BadRequest(name)
    return n


def _page(ctx, default=DEFAULT_PAGE, maximum=MAX_PAGE):
    return _int(ctx, "limit", default, 1, maximum), _int(ctx, "offset", 0, 0, 10 ** 9)


# ---------------------------------------------------------------- shaping
def _epoch(dt):
    return None if dt is None else dt.timestamp()


def alert_id(alert):
    return ALERT_ID_SEP.join(alert.key)


def parse_alert_id(text):
    parts = text.split(ALERT_ID_SEP, 2)
    if len(parts) != 3 or not all(parts):
        return None
    return tuple(parts)


def alert_json(a):
    d = a.to_dict()
    d["id"] = alert_id(a)
    d["open"] = a.is_open
    return d


def waiting_json(item, seen_store=None):
    lines = []
    for line in (item.body or "").split("\n"):
        lines.append("[line hidden]" if looks_secret(line) else line)
    body = "\n".join(lines).strip()
    truncated = len(body) > WAITING_BODY_MAX
    if truncated:
        body = body[:WAITING_BODY_MAX].rstrip() + "\u2026"
    d = {"id": item.id, "status": item.status, "kind": item.kind, "from": item.from_dept,
         "session": item.session, "created": item.created.timestamp(),
         "options": list(item.options) if item.options else None,
         "body": body, "body_truncated": truncated}
    d.update(waiting_extra_fields(item, seen_store))
    # RW1: same read as waiting_answer.load_item (default false; junk values are false)
    d["free_text"] = parse_bool(item.extra.get("free_text"))
    return d


def usage_json(status, pause_flag, pause_info=None):
    r = status.reading
    return {"state": status.state, "problem": status.problem, "age_s": status.age_seconds,
            "taken_at": r.taken_at if r else None,
            "five_hour_pct": r.five_hour_pct if r else None,
            "weekly_pct": r.weekly_pct if r else None,
            "five_hour_resets_at": r.five_hour_resets_at if r else None,
            "weekly_resets_at": r.weekly_resets_at if r else None,
            "source": r.source if r else None,
            "at_floor": list(status.at_floor), "pause_recommended": status.pause_recommended,
            "pause_flag": bool(pause_flag),
            # AP2 (W2's flag): `paused` while the flag file exists; `pause` is its contents
            "paused": bool(pause_flag),
            "pause": _pause_json(pause_info) if pause_flag else None,
            "floors": {"weekly_pct": 85.0, "five_hour_pct": 80.0}}


def _pause_json(info):
    info = info if isinstance(info, dict) else {}
    floors = info.get("floors")
    return {"reason": info.get("reason") if isinstance(info.get("reason"), str) else "paused",
            "reading_time": info.get("reading_time"),
            "floors": list(floors) if isinstance(floors, list) else [],
            "set_at": info.get("set_at")}


def peer_json(c):
    return {"server_id": c.peer, "status": c.status, "alert": c.alert,
            "down_since": c.down_since, "text": c.text or None}


def job_json(rt, row, now):
    job, st = row.job, row.status
    nxt = job.next_expected_at
    if nxt is None and job.schedule is not None:
        nxt = job.schedule.next_after(rt.now_dt(now))
    fires = []
    for f in row.fire_statuses[-FIRES_SHOWN:]:
        pending = f.detail == PENDING_DETAIL
        fires.append({"expected_at": _epoch(f.expected_at), "status": "pending" if pending else f.status,
                      "detail": f.detail, "started_at": _epoch(f.started_at),
                      "ended_at": _epoch(f.ended_at), "exit_code": f.exit_code})
    return {"id": "%s:%s" % (job.server_id or rt.config.server_id, job.label), "label": job.label,
            "server_id": job.server_id or rt.config.server_id, "department_id": job.department_id,
            "kind": job.kind, "schedule": job.schedule_text, "next_expected_at": _epoch(nxt),
            "expires_at": _epoch(job.expires_at), "grace_s": job.grace.total_seconds(),
            "duplicate_runs": getattr(row, "duplicates", 0),
            "status": st.status, "status_detail": st.detail, "expected_at": _epoch(st.expected_at),
            "fires": fires}


# ---------------------------------------------------------------- routes
def install(rt):
    router = rt.app.router

    def route(method, path):
        def deco(fn):
            def handler(ctx):
                rt.touch(ctx.caller)
                try:
                    return fn(ctx)
                except BadRequest as e:
                    return _bad(e.field)
            router.add(method, path, handler)
            return fn
        return deco

    @route("GET", "/v1/state")
    def state(ctx):
        now = rt.now()
        sessions = rt.derive_sessions(now)
        depts = rt.departments()
        rows, job_problems = rt.job_rows(now)
        items, wproblems = rt.waiting_items()
        usage = rt.usage(now)
        alerts = rt.alert_store.open_alerts(server=rt.config.server_id)
        peers = rt.peer_conditions(now, rows)
        server = rt.store.server.to_dict()
        server["load_note"] = rt._load_probe()
        by_dept = {}
        for s in sessions:
            by_dept.setdefault(s.department_id, []).append(s)
        out_depts = []
        for d in depts:
            ds = by_dept.get(d.id, [])
            out_depts.append({
                "id": d.id, "name": d.name, "folder": d.folder, "server_id": d.server_id,
                "workspaces": list(d.workspaces), "sensitive": d.sensitive,
                "stall_minutes": d.stall_minutes,
                "state": state_mod.worst_state(s.state for s in ds if s.state),
                "session_count": len(ds),
                "jobs": sum(1 for r in rows if r.job.department_id == d.id),
                "waiting_count": sum(1 for i in items if i.from_dept == d.id),
                "open_alerts": sum(1 for a in alerts if a.department == d.id)})
        count = lambda st: sum(1 for s in sessions if s.state == st and not s.stale)
        job_n = lambda st: sum(1 for r in rows if r.status.status == st)
        attention = {
            "needs_approval": count(state_mod.BLOCKED_APPROVAL),
            "questions": count(state_mod.WAITING),
            "stalled": count(state_mod.STALLED),
            "gone": count(state_mod.GONE),
            "duplicates": sum(1 for s in sessions if s.duplicate and not s.stale),
            "jobs_missed": job_n("missed"), "jobs_failed": job_n("failed"), "jobs_late": job_n("late"),
            "waiting_items": len(items),
            "servers_down": (0 if rt.store.server.reachable else 1) + sum(1 for c in peers if c.alert),
            "usage_floors": len(usage.at_floor),
            "open_alerts": len(alerts),
            "urgent_alerts": sum(1 for a in alerts if a.severity == "urgent")}
        attention["total"] = sum(attention[k] for k in (
            "needs_approval", "questions", "stalled", "gone", "duplicates", "jobs_missed",
            "jobs_failed", "waiting_items", "servers_down", "usage_floors"))
        problems = [p for p in (rt.departments_problem, rt.alert_store.load_problem,
                                rt.feed.last_error if not rt.store.server.reachable else None,
                                rt.search_problem) if p]
        problems += job_problems + ["waiting: %s: %s" % pr for pr in wproblems]
        return 200, {
            "generated_at": now, "bridge": {"version": VERSION, "server_id": rt.config.server_id},
            "read_only": rt.read_only, "paused": rt.pause_flag(),
            "server": server, "counter": rt.store.counter,
            "peers": [peer_json(c) for c in peers],
            "workspaces": [w.to_dict() for w in rt.store.workspaces()],
            "sessions": [s.to_dict() for s in sessions],
            "departments": out_depts,
            "unassigned_sessions": len(by_dept.get(None, [])),
            "attention": attention, "problems": problems[:20]}

    @route("GET", "/v1/jobs")
    def jobs(ctx):
        now = rt.now()
        rows, problems = rt.job_rows(now)
        rows = rows + rt.session_cron_rows()
        _, cron_problems = rt.session_crons()
        problems = problems + ["session crons: %s" % p for p in cron_problems]
        return 200, {"generated_at": now, "jobs": [job_json(rt, r, now) for r in rows],
                     "problems": problems[:20]}

    @route("GET", "/v1/waiting")
    def waiting_route(ctx):
        items, problems = rt.waiting_items()
        store = seen_store_for(rt)
        return 200, {"generated_at": rt.now(),
                     "items": [waiting_json(i, store) for i in items],
                     "total": len(items),
                     "problems": [{"file": f, "reason": r} for f, r in problems][:20]}

    @route("GET", "/v1/usage")
    def usage_route(ctx):
        now = rt.now()
        d = usage_json(rt.usage(now), rt.pause_flag(), rt.pause_info())
        d["generated_at"] = now
        return 200, d

    @route("GET", "/v1/usage/history")
    def usage_history_route(ctx):
        hours = _int(ctx, "hours", usage_history_mod.DEFAULT_HOURS,
                     usage_history_mod.MIN_HOURS, usage_history_mod.MAX_HOURS)
        return 200, rt.usage_history_body(hours, rt.now())

    @route("GET", "/v1/graph")
    def graph(ctx):
        finished = _flag(ctx, "finished_24h", False)
        return 200, rt.graph(finished_24h=finished)

    @route("GET", "/v1/flow")
    def flow_route(ctx):
        """FL1: flow events from the last hour (ids, nodes, kinds and times only; no text)."""
        raw = _q(ctx, "since")
        since = None
        if raw not in (None, ""):
            try:
                since = float(raw)
            except ValueError:
                raise BadRequest("since")
            if since != since or since in (float("inf"), float("-inf")):
                raise BadRequest("since")
        events = rt.flow.events(since)
        return 200, {"generated_at": rt.now(), "since": since, "events": events,
                     "total": len(events)}

    @route("GET", "/v1/kanban")
    def kanban_route(ctx):
        project = _q(ctx, "project") or None
        department = _q(ctx, "department") or None
        d = rt.kanban_board().to_dict(project, department)
        d["generated_at"] = rt.now()
        d["filter"] = {"project": project, "department": department}
        return 200, d

    @route("GET", "/v1/alerts")
    def alerts_route(ctx):
        include_resolved = _flag(ctx, "include_resolved", False)
        limit, offset = _page(ctx)
        now = rt.now()
        open_alerts = rt.alert_store.open_alerts()
        open_alerts.sort(key=lambda a: (a.severity != "urgent", -a.opened_at))
        rows = list(open_alerts)
        if include_resolved:
            rows += rt.alert_store.recent(now)
        return 200, {"generated_at": now, "total": len(rows), "open_count": len(open_alerts),
                     "limit": limit, "offset": offset,
                     "alerts": [alert_json(a) for a in rows[offset:offset + limit]]}

    @route("GET", "/v1/journal")
    def journal_list(ctx):
        limit, offset = _page(ctx, JOURNAL_PAGE, JOURNAL_MAX_PAGE)
        today = rt.journal_today()
        # Today is always listed: its page is built on demand (and stored only at 23:55).
        days = [today] + [d for d in rt.journal_days() if d != today]
        return 200, {"today": today, "total": len(days), "limit": limit,
                     "offset": offset, "days": days[offset:offset + limit]}

    @route("GET", "/v1/journal/<date>")
    def journal_day(ctx):
        date = ctx.params["date"]
        if len(date) != 10 or date[4] != "-" or date[7] != "-" or not date.replace("-", "").isdigit():
            return _bad("date")
        try:
            import datetime
            datetime.date.fromisoformat(date)
            text = rt.journal_page(date)   # never writes; today cached 60 s (SR1 F6)
        except ValueError:
            return _bad("date")
        if text is None:
            return 404, {"error": "not found"}
        return 200, {"date": date, "today": date == rt.journal_today(), "markdown": text}

    @route("GET", "/v1/devices")
    def devices(ctx):
        by_node, err = rt.app.devices.current()
        seen = rt.last_seen()
        names = sorted(by_node.values())
        out = {"devices": [{"name": n, "last_seen": seen.get(n)} for n in names]}
        if err:
            out["problem"] = "device list unreadable"
        return 200, out

    @route("GET", "/v1/search")
    def search_route(ctx):
        # Tier 0. Rate-limited per device; only an aggregate count per device and day is kept
        # (the request's audit line has the path without the query).
        q = _q(ctx, "q") or ""
        filters = {}
        for name, key in (("department", "department"), ("session", "session"),
                          ("role", "role"), ("from", "since"), ("to", "until")):
            v = _q(ctx, name)
            if v not in (None, ""):
                filters[key] = v
        cursor = _q(ctx, "cursor")
        offset = 0
        if cursor not in (None, ""):
            if not cursor.isdigit() or len(cursor) > 6:
                return _bad("cursor")
            offset = int(cursor)
        limit = _int(ctx, "limit", search_mod.DEFAULT_LIMIT, 1, search_mod.MAX_LIMIT)
        device = ctx.caller.device_name or ctx.caller.node
        try:
            res = rt.search.search(q, filters, device=device, limit=limit, offset=offset)
        except search_mod.RateLimited as e:
            return 429, {"error": "rate_limited", "retry_after": round(e.retry_after, 1)}
        except search_mod.SearchError as e:
            return 400, {"error": "bad request", "field": _search_field(ctx, str(e))}
        nxt = res.get("next_offset")
        res["next_cursor"] = str(nxt) if nxt is not None else None
        res["cursor"] = str(offset)
        res["generated_at"] = rt.now()
        res["filter"] = {"q_terms": len(search_mod.build_match_query(q)[1]),
                         "department": filters.get("department"), "session": filters.get("session"),
                         "role": filters.get("role"), "from": filters.get("since"),
                         "to": filters.get("until")}
        return 200, res

    @route("GET", "/v1/transcripts/<session_id>")
    def transcript_route(ctx):
        # Tier 1 read: `transcript_open` is written to the audit log before anything returns.
        sid = ctx.params["session_id"]
        # Paged (SR1 F5): `before` / `after` take a cursor from an earlier page (not both);
        # `limit` is 1..TRANSCRIPT_MAX_MESSAGES messages. The page carries `before_cursor`
        # and `after_cursor` for the next request.
        subs = _flag(ctx, "subagents", False)
        before, after = _q(ctx, "before") or None, _q(ctx, "after") or None
        if before and after:
            return _bad("before")
        limit = _int(ctx, "limit", search_mod.TRANSCRIPT_DEFAULT_MESSAGES, 1,
                     search_mod.TRANSCRIPT_MAX_MESSAGES)
        device = ctx.caller.device_name or ctx.caller.node
        try:
            data = rt.search.open_transcript(sid, device, include_subagents=subs,
                                             before=before, after=after, limit=limit)
        except search_mod.CursorError:
            return _bad("after" if after else "before")
        except search_mod.RateLimited as e:          # before OSError: TranscriptRateLimited is both
            return 429, {"error": "rate_limited", "retry_after": round(e.retry_after, 1)}
        except search_mod.SearchError:
            return _bad("session_id")
        except search_mod.NotAvailable:
            return 410, {"error": "older_than_retention",
                         "retention_days": getattr(rt.config, "search_retention_days", 90)}
        except KeyError:
            return 404, {"error": "not found"}
        except (AuditError, OSError):
            return 503, {"error": "unavailable"}
        data["generated_at"] = rt.now()
        return 200, data

    if not rt.read_only:
        router.add("POST", "/v1/alerts/<key>/ack", _ack_handler(rt))


def _search_field(ctx, message):
    """Which query parameter a SearchError is about (for the 400's `field`)."""
    if "session" in message:
        return "session"
    if "role" in message:
        return "role"
    if "date" in message:
        for name, eod in (("from", False), ("to", True)):
            v = _q(ctx, name)
            if v:
                try:
                    search_mod._to_epoch(v, end_of_day=eod)
                except search_mod.SearchError:
                    return name
    return "q"


def _ack_handler(rt):
    """POST /v1/alerts/<id>/ack (registered only when the bridge is read-write)."""

    def ack(ctx):
        # The only write. Browsers can send simple cross-site POSTs; the native app sends no Origin.
        if ctx.headers.get("Origin") is not None:
            return 403, {"error": "forbidden"}
        key = parse_alert_id(ctx.params["key"])
        if key is None:
            return _bad("key")
        store = rt.alert_store
        alert = store.get(key)
        if alert is None:
            return 404, {"error": "not found"}
        if not alert.is_open:
            return 409, {"error": "not open"}
        device = ctx.caller.device_name
        if alert.acknowledged_by:
            return 200, {"acknowledged": True, "already": True, "alert": alert_json(alert)}
        try:        # audit line first; if it cannot be written, do nothing
            rt.app.audit.append({"event": "alert.ack", "action": "alert_ack", "result": "acknowledged",
                                 "method": ctx.method, "path": "/v1/alerts/<id>/ack",
                                 "peer": ctx.peer_ip, "server_id": rt.config.server_id,
                                 "device": device, "node": ctx.caller.node,
                                 "alert": alert_id(alert), "kind": alert.kind,
                                 "department_id": alert.department})
        except (AuditError, OSError):
            return 503, {"error": "unavailable"}
        if not store.acknowledge(key, device):
            return 409, {"error": "not open"}
        return 200, {"acknowledged": True, "already": False, "alert": alert_json(store.get(key))}

    def handler(ctx):
        rt.touch(ctx.caller)
        return ack(ctx)
    return handler
