#!/usr/bin/env python3
"""Dump the bridge's REAL JSON, for the Swift Kit's contract tests (SK1f).

    python3 tools/dump_contract_fixtures.py <outdir>

Builds the bridge app the way the route tests do (the AP2 integration harness for HTTP, the
streaming harness for the WebSocket): fake herdr, fake whois, temp state folders, HTTP on
127.0.0.1 port 0. It then writes the body of every read route the Kit decodes, the control and
lifecycle answers, one error body per error code reachable with fakes, and the stream `snapshot`,
`changes`, `heartbeat`, `pong`, `stream_opened`, `frame`, `stream_closed` and (optional) `flow` messages.

Never touches the real herdr, `~/.local/state` or any non-loopback address. Standard library only.
All data is the tests' placeholder data; the output is checked for real names by
tests/test_contract_fixtures.py.

Output: `<name>.json` per message, plus `_index.json` ({name: {method, path, status, ...}}).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(os.path.dirname(HERE), "bridge")
if BRIDGE not in sys.path:
    sys.path.insert(0, BRIDGE)

import tests  # noqa: E402,F401  (FX0: installs the kill tripwire before anything else)
import base64  # noqa: E402
import copy  # noqa: E402
import json  # noqa: E402
import unittest  # noqa: E402

from console_bridge.whois import Identity  # noqa: E402

from tests import test_ap2_integration as ap2  # noqa: E402
from tests import test_streaming as st  # noqa: E402
from tests.test_control import PERM_HASH  # noqa: E402
from tests.test_server import MAC, OWNER  # noqa: E402
from tests.test_websocket import WSClient  # noqa: E402

# The files a complete dump contains (the test module checks this list).
EXPECTED = [
    "health", "whoami", "state", "jobs", "waiting", "usage", "usage_at_floor", "usage_history", "graph", "kanban", "flow",
    "alerts", "alert_ack", "journal_list", "journal_day", "devices", "audit", "audit_export_json",
    "search", "transcript",
    "sent_text", "pending_approve", "pending_keys", "pending_list", "pending_cancel", "confirm_sent",
    "pending_lifecycle_start", "pending_lifecycle_stop", "lifecycle_done", "waiting_seen", "waiting_answer",
    "error_bad_request", "error_forbidden", "error_not_found", "error_method_not_allowed",
    "error_not_open", "error_older_than_retention", "error_rate_limited_search",
    "error_prompt_changed", "error_use_approve", "error_secret_text", "error_agent_busy",
    "error_unknown_pane", "error_no_such_pending", "error_rate_limited_control",
    "stream_snapshot", "stream_changes", "stream_heartbeat", "stream_pong", "stream_opened",
    "stream_frame", "stream_closed", "stream_error", "stream_flow",
]


class _Dump:
    def __init__(self, outdir):
        self.outdir = outdir
        self.index = {}
        os.makedirs(outdir, exist_ok=True)

    def put(self, name, body, method="", path="", status=None):
        with open(os.path.join(self.outdir, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(body, f, indent=2, sort_keys=True)
            f.write("\n")
        self.index[name] = {"method": method, "path": path, "status": status}

    def finish(self):
        with open(os.path.join(self.outdir, "_index.json"), "w", encoding="utf-8") as f:
            json.dump(self.index, f, indent=2, sort_keys=True)
            f.write("\n")


class _Rest(ap2.Base, unittest.TestCase):
    """The AP2 harness in read-write mode (so the control and lifecycle routes exist)."""
    READ_ONLY = False

    def runTest(self):  # pragma: no cover - never run as a test
        pass


class _Stream(st.ServerStreamBase):
    def runTest(self):  # pragma: no cover - never run as a test
        pass


def _must(name, got, status):
    if got[0] != status:
        raise SystemExit("dump: %s answered %r, expected %s" % (name, got, status))
    return got[1]


def dump_rest(d):
    t = _Rest()
    t.setUp()
    try:
        rest(d, t)
    finally:
        t.doCleanups()


def rest(d, t):
    def read(name, path, status=200):
        body = _must(name, t.get(path), status)
        d.put(name, body, "GET", path, status)
        return body

    def call(name, method, path, body, status):
        got = t.request(method, path, body)
        out = _must(name, got, status)
        d.put(name, out, method, path, status)
        return out

    read("health", "/health")
    read("whoami", "/v1/whoami")
    state = read("state", "/v1/state")
    read("jobs", "/v1/jobs")
    # W3: the waiting item carries `recommended`; `seen_at`/`seen_by` are set by the /seen call just before it.
    ap2.write(os.path.join(t.config.agents_root, "waiting", "w1.md"),
              "---\nid: %s\nstatus: open\nkind: decision\nfrom: workshop\n"
              "created: 2026-12-18T09:00\noptions: [A, B]\nrecommended: A\n---\nPick one.\n"
              % ap2.WAITING_ID)
    call("waiting_seen", "POST", "/v1/waiting/%s/seen" % ap2.WAITING_ID, None, 200)
    read("waiting", "/v1/waiting")
    read("usage", "/v1/usage")
    read("graph", "/v1/graph?finished_24h=1")
    read("kanban", "/v1/kanban")
    # FL1: one flow event (a new waiting item); the first call only sets the baseline.
    t.rt.flow.observe_waiting([])
    t.rt.flow.observe_waiting(t.rt.waiting_items()[0])
    read("flow", "/v1/flow?since=0")
    store = t.rt.alert_store
    store.open("linux", "missed_job", "sensitive-morning", "urgent", ap2.NOW - 900,
               text="sensitive-morning did not run on time", department="workshop")
    store.open("linux", "usage_floor", "weekly", "normal", ap2.NOW - 7200, text="weekly usage at the floor")
    store.resolve(("linux", "usage_floor", "weekly"), ap2.NOW - 3600, note="usage reset")
    read("alerts", "/v1/alerts?include_resolved=1")
    read("journal_list", "/v1/journal")
    read("journal_day", "/v1/journal/2026-12-18")
    read("devices", "/v1/devices")
    read("audit", "/v1/audit")
    read("audit_export_json", "/v1/audit/export?format=json")
    read("search", "/v1/search?q=zebra")
    read("transcript", "/v1/transcripts/" + ap2.SID)

    # A usage reading over both floors (the bridge says "pause_recommended"; the pause flag is
    # a separate file, so `paused` stays false).
    ap2.write(os.path.join(t.config.state_dir, "usage.json"), json.dumps(
        {"time": ap2.NOW - 60, "five_hour_pct": 91, "weekly_pct": 86, "source": "manual"}))
    read("usage_at_floor", "/v1/usage")

    # Usage history (U1): a few readings and one floor event, written the way the watcher does.
    hist = [{"t": ap2.NOW - 7200 + 600 * i, "five_hour_pct": 40.0 + 10 * i, "weekly_pct": 80.0 + i,
             "five_hour_resets_at": None, "weekly_resets_at": None} for i in range(12)]
    ap2.write(os.path.join(t.config.state_dir, "usage-history.jsonl"),
              "".join(json.dumps(r, sort_keys=True) + "\n" for r in hist))
    ap2.write(os.path.join(t.config.state_dir, "usage-events.jsonl"), "".join(
        json.dumps(e, sort_keys=True) + "\n" for e in (
            {"t": ap2.NOW - 3600, "kind": "floor_reached", "floor": "five_hour",
             "five_hour_pct": 80.0, "weekly_pct": 85.0},
            {"t": ap2.NOW - 3590, "kind": "pause_set", "floor": None,
             "five_hour_pct": 80.0, "weekly_pct": 85.0})))
    read("usage_history", "/v1/usage/history")

    # Alerts: acknowledge the open one (200), then the resolved one (409 "not open").
    call("alert_ack", "POST", "/v1/alerts/linux:missed_job:sensitive-morning/ack", None, 200)
    call("error_not_open", "POST", "/v1/alerts/linux:usage_floor:weekly/ack", None, 409)

    # ---- control
    call("sent_text", "POST", "/v1/input/text", {"terminal_id": "term_aaa2", "text": "run the tests"}, 200)
    pend = call("pending_approve", "POST", "/v1/approve",
                {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH}, 202)
    kp = call("pending_keys", "POST", "/v1/input/keys", {"terminal_id": "term_aaa2", "keys": ["esc"]},
              202)["pending"]
    read("pending_list", "/v1/pending")
    call("pending_cancel", "POST", "/v1/pending/%s/cancel" % kp["id"], {"hash": kp["hash"]}, 200)  # PC1
    p = pend["pending"]
    call("confirm_sent", "POST", "/v1/confirm", {"id": p["id"], "hash": p["hash"]}, 200)
    call("error_prompt_changed", "POST", "/v1/approve",
         {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": "0" * 64}, 409)
    call("error_use_approve", "POST", "/v1/input/keys", {"terminal_id": "term_bbb1", "keys": ["1"]}, 409)
    call("error_secret_text", "POST", "/v1/input/text",
         {"terminal_id": "term_aaa2", "text": "password=hunter2hunter2"}, 422)
    call("error_agent_busy", "POST", "/v1/input/text", {"terminal_id": "term_aaa1", "text": "hello"}, 409)
    call("error_unknown_pane", "POST", "/v1/input/text", {"terminal_id": "term_nope", "text": "hi"}, 404)
    call("error_no_such_pending", "POST", "/v1/confirm", {"id": "nope", "hash": "nope"}, 404)

    # ---- lifecycle and waiting answer
    call("pending_lifecycle_start", "POST", "/v1/departments/ops/start", {}, 202)
    call("pending_lifecycle_stop", "POST", "/v1/departments/ops/stop", {}, 202)
    lp = t.get("/v1/pending")[1]["pending"]
    start = [x for x in lp if x.get("action") == "department_start"]
    if start:
        call("lifecycle_done", "POST", "/v1/confirm", {"id": start[0]["id"], "hash": start[0]["hash"],
                "typed_name": start[0].get("department_name") or "Ops"}, 200)
    else:
        raise SystemExit("dump: no department_start pending in %r" % lp)
    call("waiting_answer", "POST", "/v1/waiting/%s/answer" % ap2.WAITING_ID, {"answer": "A"}, 200)

    # ---- plain errors
    got = t.get("/v1/alerts?limit=abc")
    d.put("error_bad_request", _must("error_bad_request", got, 400), "GET", "/v1/alerts?limit=abc", 400)
    got = t.get("/v1/nope")
    d.put("error_not_found", _must("error_not_found", got, 404), "GET", "/v1/nope", 404)
    got = t.request("DELETE", "/v1/state")
    d.put("error_method_not_allowed", _must("error_method_not_allowed", got, 405), "DELETE", "/v1/state", 405)
    t.as_node("nOTHER1CNTRL", OWNER)
    got = t.get("/v1/state")
    d.put("error_forbidden", _must("error_forbidden", got, 403), "GET", "/v1/state", 403)
    t.as_node(MAC, OWNER)
    got = t.get("/v1/transcripts/" + ap2.OLD_SID)
    d.put("error_older_than_retention", _must("error_older_than_retention", got, 410),
          "GET", "/v1/transcripts/<id>", 410)
    status = None
    for _ in range(40):
        got = t.get("/v1/search?q=zebra")
        if got[0] == 429:
            status = got
            break
    if status is None:
        raise SystemExit("dump: search never rate limited")
    d.put("error_rate_limited_search", status[1], "GET", "/v1/search", 429)
    # Control rate limit: 3 approvals a minute per device.
    got = None
    for _ in range(6):
        got = t.request("POST", "/v1/approve",
                        {"terminal_id": "term_bbb1", "option": "1", "prompt_hash": PERM_HASH})
        if got[0] == 429:
            break
    if got is None or got[0] != 429:
        raise SystemExit("dump: control never rate limited: %r" % (got,))
    d.put("error_rate_limited_control", got[1], "POST", "/v1/approve", 429)


def dump_stream(d):
    t = _Stream()
    t.setUp()
    try:
        c, snap = t.open_client()
        d.put("stream_snapshot", snap, "WS", "/v1/stream", None)
        hb = c.recv_json(type="heartbeat", timeout=3)
        d.put("stream_heartbeat", hb, "WS", "/v1/stream", None)
        c.send_json({"op": "ping", "id": "abc"})
        d.put("stream_pong", c.recv_json(type="pong"), "WS", "/v1/stream", None)
        for p in t.snap["panes"]:
            if p["terminal_id"] == "term_aaa1":
                p["agent_status"] = "done"
        for a in t.snap.get("agents", []):
            if a.get("terminal_id") == "term_aaa1":
                a["agent_status"] = "done"
        t.store.apply_snapshot(copy.deepcopy(t.snap))
        d.put("stream_changes", c.recv_json(type="changes"), "WS", "/v1/stream", None)
        c.send_json({"op": "open", "terminal_id": "term_aaa1", "cols": 120, "rows": 40})
        d.put("stream_opened", c.recv_json(type="stream_opened"), "WS", "/v1/stream", None)
        frame = c.recv_json(type="frame")
        base64.b64decode(frame["bytes"])
        d.put("stream_frame", frame, "WS", "/v1/stream", None)
        c.send_json({"op": "close", "terminal_id": "term_aaa1"})
        d.put("stream_closed", c.recv_json(type="stream_closed"), "WS", "/v1/stream", None)
        c.send_json({"op": "open", "terminal_id": "term_nope", "cols": 120, "rows": 40})
        d.put("stream_error", c.recv_json(type="error"), "WS", "/v1/stream", None)
        # FL1: an optional flow message (a department asks Owner)
        from console_bridge import flow as flow_mod
        from console_bridge.readers.waiting import WaitingItem
        from datetime import datetime
        tracker = flow_mod.FlowTracker(clock=lambda: ap2.NOW, local_server_id="linux")
        tracker.observe_waiting([])
        t.hub.flow = tracker
        c2, _ = t.open_client()
        tracker.observe_waiting([WaitingItem(
            id="2026-12-18-workshop-001", status="open", kind="decision", from_dept="workshop",
            created=datetime(2026, 12, 18, 9, 0), body="")])
        d.put("stream_flow", c2.recv_json(type="flow"), "WS", "/v1/stream", None)
    finally:
        t.doCleanups()


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    d = _Dump(argv[1])
    dump_rest(d)
    dump_stream(d)
    d.finish()
    missing = [n for n in EXPECTED if n not in d.index]
    if missing:
        print("dump: missing %s" % missing, file=sys.stderr)
        return 1
    print("wrote %d files to %s" % (len(d.index), argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
