# Agent Console bridge API, version 1

One bridge runs on each agent server (the Linux server today). The Mac app's Swift types (M1) are written
from this file. Section references such as "plan section 3" in code comments point to the original design notes, which are not part of this repository.

**Read-only by default.** With `"read_only": true` in `bridge.json`, or with the key left out, the
bridge registers **no write route at all** (section 10): only the reads of sections 2, 4, 6 and 7
exist, and every write path answers `404` like any unknown path. `/v1/state.read_only` says which
mode the bridge is in. With `"read_only": false` the write routes are the alert ack (section 2),
control (section 5), the waiting answer (section 8) and lifecycle (section 9); control and lifecycle
are the only ways any input reaches a terminal.

Source of truth in code: `console_bridge/api.py` (routes), `flow.py` (flow events), `app.py` (data and wiring), `server.py`
(gate), `streaming.py` (stream), `control.py`, `lifecycle.py`, `routes_lifecycle.py`,
`waiting_answer.py`, `routes_waiting.py`, `routes_audit.py`, `search.py`. The JSON below was produced
by the integration test fixtures (`tests/test_app_integration.py`, `tests/test_ap2_integration.py`);
long lists are shortened with `...`. The older per-wave route notes in `bridge/docs/` are kept for
history; this file supersedes them.

## 1. Conventions

- **Transport.** HTTP (or HTTPS when the bridge has `tls_cert`/`tls_key`) on the server's vpn
  address and `listen_port`. Every response is `application/json` with `Cache-Control: no-store`.
  Requests have no body except the write routes (sections 5, 8, 9), which take JSON with
  `Content-Type: application/json` (control at most 32 KiB, waiting answer 16 KiB, lifecycle 1 KiB). Request target at most 2048
  characters; other bodies at most 64 KiB.
- **Access.** Every request is checked by VPN identity (whois), before routing: the caller
  must be the owner, on a listed device, not a tagged node and not the server itself. There are
  no tokens or logins. A refused request is always `403 {"error":"forbidden"}` whatever the
  reason; the reason is only in the audit log. A peer agent server may call `GET /health` and
  nothing else. Unknown paths give 404 and wrong methods 405, but only after the access check
  (an unlisted device sees 403 for every path).
- **How whois is asked (WB1, decision 14.33).** `bridge.json` key `whois_backend`:
  `"localapi"` (the default) asks tailscaled's LocalAPI over its Unix socket (`whois_socket`,
  default `/run/tailscale/tailscaled.sock`); `"vpn_cli"` runs the VPN app's own tool
  (`vpn_cli`, default `/Applications/Tailscale.app/Contents/MacOS/Tailscale`) as
  `[vpn_cli, "whois", "--json", "<ip>:<port>"]`, for the Mac, whose GUI app has no socket.
  Both answers are parsed the same way, cached 30 s per peer IP, and fail closed: a timeout (2 s),
  a non-zero exit, more than 1 MiB of output, bad JSON or a missing field refuses the request
  (403). The CLI is only ever run with `whois`, no shell, no stdin, and an environment of exactly
  `PATH=/usr/bin:/bin`, `HOME` and `TAILSCALE_BE_CLI=1` (WB2, D1: the Mac's GUI binary acts as its
  CLI only when it sees `TAILSCALE_BE_CLI=1`; nothing else is passed from the bridge's
  environment); no VPN state or token file is read. `check-config --probe-whois` (off unless asked) runs one
  lookup of `listen_host` through the configured backend and prints `whois probe: ok (<node
  name>)` or `whois probe: FAILED: <short reason>`, exiting non-zero on failure.
- **Host header (FX1).** Checked first, before whois: it must name this server, i.e.
  `listen_host` or one of `host_names` in `bridge.json` (e.g. `server1.<vpn>.ts.net`),
  case-insensitive, with no port or the server's own port. A missing, repeated or foreign `Host`
  gets 403 on every path, `/health` included. This stops DNS-rebinding pages. The app must
  connect by the server's vpn IP or a listed name.
- **Browsers.** A request carrying `Origin` or any `Sec-Fetch-*` header is refused (403) on
  every path except `/health`: reads, write routes and the stream alike. The native app must send
  none of them. (This check runs before routing, so in read-only mode a write route with `Origin`
  also gets 403.) Refused lines are audited as `event: "request.refused"` with
  `code: "host_not_allowed"` or `"browser_origin"`.
- **Front-door limits (FX1).** At most 64 open connections in total and 16 from one address
  (WebSockets included). Extra connections are closed at once without a reply. The request line
  and headers must arrive within 10 s, and a body within another 10 s (otherwise 408). Request
  fields kept in the audit log are cut to 200 characters. Refused-request lines are capped at 60
  a minute per address; past that a `refused.summary` line a minute gives the count.
- **Versioning.** Paths start with `/v1`. New optional fields may be added to objects; clients
  must ignore fields they do not know, and (section 4) stream messages of a `type` they do not
  know. `GET /health` is unversioned.
- **Times.** Epoch seconds as a JSON number (float, UTC) everywhere, except Kanban cards
  (`started_at`, `finished_at`, `updated_at`), which are ISO 8601 strings with a UTC offset, and
  journal dates, which are `YYYY-MM-DD` strings in the bridge's local zone (America/New_York).
  `null` means unknown or not applicable. Durations are seconds (`*_s`).
- **Lists** are wrapped in an object (`{"alerts": [...], "total": n}`), never a bare array.
  Where a list can grow (alerts, journal days) there is paging: `limit` (1 to the route's
  maximum) and `offset` (0 or more).
- **Server and ids.** A session is keyed `(server_id, terminal_id)`. `terminal_id` is stable;
  `pane_id` can change when a pane moves. The app merges several bridges by `server_id`.

### Errors

| status | body | when |
|---|---|---|
| 400 | `{"error":"bad request","field":"<query or path name>"}` | bad query value or path segment (`field` names it); also an unparsable body |
| 403 | `{"error":"forbidden"}` | any access refusal; a foreign `Host`; any browser request (`Origin`, `Sec-Fetch-*`) |
| 408 | `{"error":"bad request"}` | the body did not arrive within 10 s |
| 404 | `{"error":"not found"}` | unknown path (including every write route in read-only mode), unknown alert, journal day with no page, unknown transcript |
| 405 | `{"error":"method not allowed"}` | wrong method for a known path |
| 409 | `{"error":"not open"}` | acknowledging an alert that has resolved |
| 410 | `{"error":"older_than_retention","retention_days":90}` | a transcript with nothing inside the retention window |
| 429 | `{"error":"rate_limited","retry_after":s}` plus a `Retry-After` header (whole seconds) | search: more than 30 searches a minute from this device; transcripts: more than 10 opens or pages a minute |
| 411/413 | `{"error":"bad request"}` / `{"error":"body too large"}` | chunked or oversize body |
| 414 | `{"error":"uri too long"}` | |
| 500 | `{"error":"internal"}` | a handler crashed (detail only in the bridge's log) |
| 503 | `{"error":"unavailable"}` | the audit line could not be written (everything except `/health` is refused) |

The write routes add their own refusals, `{"error":"refused","code":...,"message":...}`, with
the statuses 400, 404, 409, 410, 422, 429, 502 and 504 (sections 5, 8, 9), plus 415 for a wrong
`Content-Type`. Their `rate_limited` 429 also carries `retry_after` and the same `Retry-After`
header (section 5, Limits).

## 2. Routes

### `GET /health`
Allowed for devices and peer servers. `{"ok":true,"server_id":"linux","version":"0.1.0"}`

### `GET /v1/whoami`
`{"device":"Mac","node":"<StableID of the caller>","role":"device","server_id":"linux"}`.
(`node` is the caller's own node id. No other device's node id is ever returned.)

### `GET /v1/state`
Everything the Fleet and Attention screens need in one call. The same data is pushed on the
WebSocket stream (section 3); poll this route as a fallback.

```json
{
  "generated_at": 1797606000.0,
  "bridge": {"version": "0.1.0", "server_id": "linux"},
  "read_only": true,
  "paused": false,
  "server": { "...Server...": "see types" },
  "peers": [{"server_id": "mac", "status": "up", "alert": false, "down_since": null, "text": null}],
  "counter": 6,
  "workspaces": [ { "...Workspace...": "" } ],
  "sessions":   [ { "...Session...": "" } ],
  "departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop", "server_id": "linux",
     "workspaces": ["workshop"], "sensitive": false, "stall_minutes": 30,
     "state": "working", "session_count": 2, "jobs": 1, "waiting_count": 1, "open_alerts": 1}
  ],
  "unassigned_sessions": 1,
  "attention": {"needs_approval": 1, "questions": 0, "stalled": 0, "gone": 0, "duplicates": 0,
                "jobs_missed": 1, "jobs_failed": 0, "jobs_late": 0, "waiting_items": 1,
                "servers_down": 0, "usage_floors": 0, "open_alerts": 1, "urgent_alerts": 1, "total": 3},
  "problems": []
}
```

- `departments[].state` is the worst state of its sessions, in this order: `gone`,
  `blocked_approval`, `waiting`, `stalled`, `working`, `done`, `idle` (`idle` when it has none).
  `jobs` counts jobs whose `department_id` is the department; `waiting_count` counts open waiting
  items whose `from` is the department; `open_alerts` counts open alerts for it.
- `attention.total` adds `needs_approval`, `questions`, `stalled`, `gone`, `duplicates`,
  `jobs_missed`, `jobs_failed`, `waiting_items`, `servers_down` and `usage_floors`
  (`jobs_late`, `open_alerts` and `urgent_alerts` are shown but not added).
  Session counts skip sessions flagged `stale`.
- `unassigned_sessions`: sessions the department matcher could not place (`department_id` null).
- `read_only`: the bridge's mode (section 10). `paused`: the usage pause flag exists (see
  `/v1/usage`); agent sessions then carry `paused_banner: true`.
- `peers`: one entry per other server in `peer_health_urls` (empty without it). `status`: `up`,
  `unreachable` (not answering, under 5 minutes), `down` (5 minutes or more: a `server_down` alert,
  urgent), `asleep` (a Mac allowed to sleep, `mac_sleep_is_normal`: no alert unless a Mac job is
  due), `unknown` (not polled yet). Each peer's `GET /health` is polled every 60 s by its own
  thread, 3 s timeout. `attention.servers_down` counts herdr unreachable here plus peers that alert.
- `problems`: short human-readable strings (at most 20): a missing or invalid `departments.json`,
  an unreadable alert file, herdr unreachable (with the last error), job source or waiting file
  problems, a failed search index update. Show them in a "bridge notes" area; they are not errors of the request.
- A session whose open waiting item names it (`session` equal to its `terminal_id` or
  `<server_id>/<terminal_id>`) is `waiting`.

### `GET /v1/jobs`
```json
{"generated_at": 1797606000.0,
 "jobs": [{
   "id": "linux:sensitive-morning", "label": "sensitive-morning", "server_id": "linux",
   "department_id": "workshop", "kind": "systemd", "schedule": "09:35 Mon-Fri New York",
   "next_expected_at": 1797863700.0, "expires_at": null, "grace_s": 600.0, "duplicate_runs": 0,
   "status": "missed", "status_detail": "no evidence of a run 0:25:00 after the expected time",
   "expected_at": 1797604500.0,
   "fires": [{"expected_at": 1797604500.0, "status": "missed", "detail": "no evidence of a run 0:25:00 after the expected time",
              "started_at": null, "ended_at": null, "exit_code": null}]
 }],
 "problems": []}
```
- `kind`: `systemd` (Linux timers), `launchd` or `session-cron`. `schedule` and `next_expected_at` may
  be `null` (the schedule could not be parsed). `expires_at` is set only for session crons.
- **Session crons** come from `<state_dir>/session-crons.json` (written by launchers: a list of
  `{label, department, created_at, expires_at}`; missing file = none). They have no schedule,
  `status` is always `ok` with `status_detail: "session cron"`, and the watcher opens a
  `cron_expiring` alert 24 hours before `expires_at`.
- `duplicate_runs`: separate runs recorded for the latest expected fire; 2 or more raises a
  `job_duplicate` alert.
- `status` (plan section 6): `ok`, `running`, `late`, `missed`, `failed`. At expected time + `grace_s`
  (default 600) with no start evidence a job is `missed`; if evidence turns up later it becomes
  `late` (it ran, after the grace); a non-zero exit is `failed`. `status` is the outcome of the
  latest fire already past its grace; `expected_at` is that fire.
- `fires`: the last ten expected fires, oldest first. Their `status` also takes `pending`
  (the fire is due but still inside its grace). Evidence is the job's fire records
  (`~/.local/state/agent-console/jobs/<label>.jsonl`), then systemd or launchd facts.
- `department_id` comes from `departments.json`: a department's optional `jobs` list names its
  launchd labels or systemd units (`.timer` / `.service` ignored). A job named by no department
  keeps whatever its source said (`null` for systemd timers). Sensitive jobs that run late alert.
- **Sources** (config `jobs_source`): `systemd` lists the user's timers (`kind: "systemd"`; schedule
  and last-run facts from `systemctl --user`). `launchd` (the Mac) lists the plists in
  `launchd_agents_dir` (`kind: "launchd"`): the schedule comes from `StartCalendarInterval`, read in
  the bridge's zone (calendar jobs only; `StartInterval` or schedule-less plists have `schedule: null`),
  and the evidence (runs, last exit code, running) from read-only `launchctl print gui/<uid>/<label>`;
  a job that is not loaded has no evidence. Bad plists are counted in `problems`, never quoted.
  A job's command (`ProgramArguments`) is not part of this response.
- **launchd runs evidence** (LJ2): `launchctl print` has a run counter but no times, so the bridge
  keeps the last `runs` per label in its own `<state_dir>/launchd-runs.json` (mode 0600). A poll
  that sees `runs` go up counts as a start at that poll's time (`source: "launchd-runs"`; its exit
  code is `last exit code` when the job is not running). So a calendar job with no fire records is
  `ok`, not `missed`, once a poll has seen its counter rise. Precision is one poll interval (the jobs
  cache, about 30 s): a rise seen no later than expected time + `grace_s` + one poll interval is `ok`,
  later is `late`. A non-zero last exit code is `failed`. The first poll of a label infers nothing,
  and a falling counter (launchd restarted, job reloaded) resets silently. Fire records win. With no
  fire record and no rise, a calendar job is `missed` after expected time + `grace_s`. A corrupt
  state file is ignored and noted in `problems`.
- **launchd label filter** (config `launchd_label_prefixes`, default `[]`): with prefixes set, only
  labels starting with one are listed; a label named in a department's `jobs` is always listed.
  With `[]`, only department-named labels are listed if any department names a job, otherwise every
  label. Filtered plists are never passed to `launchctl`; `problems` gets a count, no names.
- `problems`: strings such as "systemd timers unreadable".

### `GET /v1/waiting`
Open waiting items from `agents/waiting/*.md`, newest first.
```json
{"generated_at": 1797606000.0, "total": 1, "problems": [],
 "items": [{"id": "2026-12-18-workshop-001", "status": "open", "kind": "decision",
            "from": "workshop", "session": null, "created": 1797584400.0,
            "options": ["A", "B"], "recommended": "A", "free_text": false,
            "seen_at": 1797590000.0, "seen_by": "iPhone",
            "body": "Pick one.\n[line hidden]\nSecond line.", "body_truncated": false}]}
```
- `free_text`: `true` or `false` (default `false`; any other value reads as `false`). Set by an optional
  front-matter key `free_text: true`. `true` means the answer route (section 8) takes a typed answer,
  not only one of the `options`.
- `recommended`: `"A"` or `null`. Set by an optional front-matter key `recommended: A`, which must be one of
  `options`. Otherwise the item still loads with `null` and `problems` gets
  `{"file": "x.md", "reason": "recommended is not one of the options"}`.
- `seen_at` (epoch seconds) and `seen_by` (device name): the **first** time any device marked the item
  seen with `POST /v1/waiting/<id>/seen` (section 8); both `null` until then.
`kind`: `question`, `decision`, `approval`, `fyi`. `body` is the item's text, cut at 4000 characters
(`body_truncated`); any line that looks like a secret is replaced by `[line hidden]`.
`problems` lists files that could not be parsed: `[{"file":"x.md","reason":"..."}]`.
Answering an item: `POST /v1/waiting/<id>/answer`; marking it seen: `POST /v1/waiting/<id>/seen`
(section 8, read-write mode only).

### `GET /v1/usage`
```json
{"generated_at": 1797606000.0, "state": "ok", "problem": null, "age_s": 60.0,
 "taken_at": 1797605940.0, "five_hour_pct": 19.0, "weekly_pct": 25.0,
 "five_hour_resets_at": null, "weekly_resets_at": null, "source": "claude-code-statusline",
 "at_floor": [], "pause_recommended": false, "pause_flag": false,
 "paused": false, "pause": null,
 "floors": {"weekly_pct": 85.0, "five_hour_pct": 80.0}}
```
When paused: `"paused": true, "pause": {"reason": "usage floor reached: weekly 91%",
"reading_time": 1797605940.0, "floors": ["weekly"], "set_at": 1797606000.0}`.
`state`: `ok`; `stale` (reading older than 30 minutes: shown, never triggers a pause); `no_source`
(no usable `usage.json`; `problem` says why and the percentages are `null`). `at_floor` is a list of
`weekly` and/or `five_hour`. `pause_flag` and `paused` are whether the `usage-pause` flag file
exists (`paused` is the name to use; `pause_flag` stays for older clients); `pause` is the flag's
contents (the reason is a fixed sentence with the percentages, never free text). The watcher (every
15 s) writes the flag when a **fresh** reading is at a floor (weekly 85 %, 5-hour 80 %) and removes
it when a fresh reading is under both; a stale or missing reading leaves it as it is. While it
exists, launchers start no new work and lifecycle refuses department **start** (`paused`); stops
still work.
`*_resets_at` are passed through as the recorder wrote them (may be a number, a string or `null`).

### `GET /v1/usage/history?hours=24`
The Usage screen's graph and floor-event list (U1). `hours` is 1 to 168 (default 24); anything
else is `400 {"error": "bad request", "field": "hours"}`. A read route: available in read-only mode.
```json
{"generated_at": 1797606000.0, "hours": 24,
 "readings": [{"t": 1797605940.0, "five_hour_pct": 19.0, "weekly_pct": 25.0}],
 "events": [{"t": 1797602400.0, "kind": "floor_reached", "floor": "five_hour",
             "five_hour_pct": 80.0, "weekly_pct": 85.0}],
 "skipped_lines": 0}
```
`readings` are sorted by time (`t` is the reading's own `taken_at`); a percentage may be `null`.
When more than 500 fall in the window they are cut into 500 equal time buckets and the last
reading of each bucket is kept. `events` are never downsampled, sorted by time. `kind` is
`floor_reached` or `floor_cleared` (`floor` is `weekly` or `five_hour`; from fresh readings only,
a stale reading changes nothing) or `pause_set` or `pause_cleared` (`floor` is `null`; the watcher
wrote or removed the `usage-pause` flag). `t` of an event is when the watcher saw it.
`skipped_lines` counts corrupt or partial lines left out of the two files.

Two files in the state folder (`~/.local/state/agent-console/`), JSON lines, appended by the
watcher every 15 s and kept for 7 days (trimmed at most once an hour, tmp + rename):
* `usage-history.jsonl`: `{"t", "five_hour_pct", "weekly_pct", "five_hour_resets_at",
  "weekly_resets_at"}`, one line per distinct `taken_at` (the same reading is never stored twice).
* `usage-events.jsonl`: `{"t", "kind", "floor", "five_hour_pct", "weekly_pct"}`, transitions only.
  After a restart the previous state is rebuilt from the last events, so none is invented.

### `GET /v1/graph?finished_24h=0|1`
The Graph screen's nodes and edges. `finished_24h=1` also returns engineers that finished in the
last 24 hours (default 0: running engineers only).
```json
{"generated_at": 1797606000.0, "window_s": 86400, "finished_24h": false,
 "nodes": [
  {"id": "coordinator", "kind": "coordinator", "label": "Coordinator", "source": "fixed", "state": null,
   "server_id": null, "terminal_id": null, "pane_id": null, "session_id": null},
  {"id": "dept:workshop", "kind": "department", "label": "Workshop", "department_id": "workshop",
   "server_id": "linux", "folder": "agents/workshop"},
  {"id": "session:linux:term_aaa1", "kind": "session", "label": "workshop", "server_id": "linux",
   "terminal_id": "term_aaa1", "pane_id": "w1:p1", "workspace_label": "workshop", "agent": "claude",
   "name": null, "cwd": "/home/user/agents/workshop", "department_id": "workshop", "state": "working"},
  {"id": "engineer:B3:1797600000", "kind": "engineer", "label": "B3", "engineer_id": "B3", "brief": "agent-console-b3",
   "model": "claude-opus-5-5", "pid": 4242, "state": "running", "started": 1797600000.0, "ended": null,
   "exit_code": null, "session_id": null, "report": null, "department_id": "workshop"},
  {"id": "subagent:<session>:<agent>", "kind": "subagent", "label": "ab12cd34", "agent_id": "...",
   "parent_session_id": "...", "started": 1797600100.0, "ended": 1797600200.0},
  {"id": "job:linux:sensitive-morning", "kind": "job", "label": "sensitive-morning", "job_kind": "systemd",
   "server_id": "linux", "department_id": "workshop"},
  {"id": "server:linux", "kind": "server", "label": "linux", "server_id": "linux", "reachable": true}],
 "edges": [
  {"from": "dept:workshop", "to": "session:linux:term_aaa1", "kind": "has_session", "source": "herdr",
   "confidence": "reliable", "first_seen": 1797606000.0, "last_seen": 1797606000.0}],
 "counts": {"nodes": {"department": 2, "coordinator": 1, "job": 1, "server": 1, "session": 3},
            "edges": {"can_route_to/fixed": 2, "has_session/herdr": 3, "runs_on/herdr": 3}},
 "meta": {"spawn_lines_malformed": 0, "spawn_exits_without_start": 0, "subagents_unlinked": 0,
          "coordinator_session_rule": null}}
```
- Coordinator's node (`id` `coordinator`) always carries `state`, `server_id`, `terminal_id`, `pane_id` and
  `session_id`. The bridge finds the coordinator's session by the first rule that matches: (a) a session whose
  department is `coordinator`; (b) a session whose `cwd` is `<agents_root>/coordinator` or below it (rule b needs
  the bridge's `agents_root`). If several sessions match the rule, the one with the latest activity
  (`last_output_at`) wins, and equal times go to the lower node id. `meta.coordinator_session_rule` is `"a"`,
  `"b"` or `null`. When a session is found, `state` is the session's state (the same value the
  session node carries), the three ids are the session's, and `session_id` is its graph id (for
  example `session:linux:term_aaa1`). A `has_session` edge runs from `coordinator` to that session, source
  `herdr`, confidence `reliable`. When no session is found, all five fields are `null` and there is
  no such edge; the Map then shows "No pane yet". Today Coordinator runs on the Mac, so the Linux server bridge
  reports `null` when the coordinator runs on another server.
- Node `kind`: `coordinator`, `department`, `session`, `engineer`, `subagent`, `job`, `server`. Which extra
  fields a node carries depends on its kind (shown above); unknown ones may appear. Engineer
  `state` is `running`, `finished` or `unknown`; an engineer node id is `engineer:<id>:<start epoch>`.
- Edge `kind`: `started`, `reports_to`, `job_fired`, `runs_on`, plus `can_route_to` (Coordinator to
  department, fixed) and `has_session` (department to session). `source`: `herdr`, `ps`, `transcript`,
  `launchd`, `systemd`, `spawns`, `fixed`. `confidence`: `reliable` or `heuristic` (draw heuristic
  edges dotted). Heuristic engineer edges may carry `candidates` (a count).
- Prompt text and command lines never appear: engineers carry only id, brief name and model.

### `GET /v1/kanban?project=&department=`
The briefs board, five columns in plan order. An empty or missing filter means all.
```json
{"generated_at": 1797606000.0, "filter": {"project": null, "department": null},
 "total": 1, "projects": ["demo"], "departments": ["workshop"], "problems": [],
 "columns": [{"name": "Brief written", "count": 1, "cards": [{
   "id": "workshop/demo-a1-first", "name": "demo-a1-first", "title": "Brief A1: first",
   "department": "workshop", "project": "demo", "model": "Sonnet", "engineer": "a1",
   "column": "Brief written", "placement_guessed": false,
   "brief_file": "/home/user/agents/workshop/briefs/demo-a1-first.md",
   "progress_file": null, "progress_guessed": false, "report_file": null, "report_guessed": false,
   "started_at": null, "finished_at": null, "times_guessed": false,
   "updated_at": "2026-12-18T18:11:46.173573+00:00",
   "waiting_item": null, "session": null, "commit": null, "exit_code": null,
   "malformed": null, "reasons": ["brief file only"]}]},
  {"name": "Running", "count": 0, "cards": []}, {"name": "Waiting on you", "count": 0, "cards": []},
  {"name": "Done", "count": 0, "cards": []}, {"name": "Committed or pushed", "count": 0, "cards": []}]}
```
Columns are always all five, in this order: `Brief written`, `Running`, `Waiting on you`, `Done`,
`Committed or pushed`; cards newest first. `*_file` fields are absolute paths on the server (a
later route opens them). Reference briefs (`*-common.md`, or a `Kind: reference` line) are not
cards. `problems`: `[{"path":"...","reason":"..."}]` for briefs that could not be read.
`placement_guessed` is true until the spawn convention (14.19) is in use. Times here are ISO strings.
Secret-looking words in a card's `title` are shown as `[hidden]` (FX3, SR1 F8).

### `GET /v1/flow?since=<epoch>` (FL1)
Message-flow events from the last hour, oldest first, at most 500: who sent what kind of message to
whom, and when. Use it to backfill after connecting to the stream (section 4, `flow`). `since` is
optional epoch seconds (a number); only events with `at` greater than it are returned. A `since`
that is not a finite number is `400` (`field: since`).
```json
{"generated_at": 1797606000.0, "since": 0.0, "total": 1,
 "events": [{"type": "flow", "id": "waiting:2026-12-18-workshop-001", "at": 1797606000.0,
             "from": "dept:workshop", "to": "owner", "kind": "waiting_new", "source": "waiting"}]}
```
**No text, ever.** An event holds no message, answer, prompt, brief or file text: only ids, graph
node ids, the kind, the source and the time. Fields:
- `id`: stable and unique among the events held; the same happening is never given a second id.
- `at`: epoch seconds when it happened (the audit line's time, the spawn's `ts`, the fire's start);
  for `waiting_new` the time the bridge first saw the item.
- `from`, `to`: graph node ids (section 2, `/v1/graph`: `coordinator`, `dept:<id>`,
  `session:<server>:<terminal>`, `engineer:<id>:<start>`, `job:<server>:<name>`) plus `owner`.
  **`owner` is not a graph node**; the app draws him itself.
- `kind` and `source`:

| kind | from, to | seen in (`source`) |
|---|---|---|
| `spawn` | the parent (`coordinator`, the parent session, else the department) to `engineer:<child>:<start>` | `spawns` (`spawns.jsonl`) |
| `input` | `owner` to the session that was sent input or an approval | `audit` (control line, `result: sent`) |
| `waiting_new` | the department (or the named session) to `owner` | `waiting` (a new open item) |
| `waiting_answer` | `owner` to the item's department | `audit` (waiting answer, `result: answered`) |
| `job_fire` | `job:<server>:<name>` to its department | `jobs` (a new fire record) |

Not observable yet: Coordinator's routing to departments (until it writes a routing line, plan 14.19);
session to session messages; a department's reply after it is answered. A job with no department has
no target and gives no event.

The tracker looks at its sources on the watcher's 15 s tick, so an event is seen up to 15 s late.
Nothing is replayed after a restart: the first pass only records what already exists. Held in memory
only: the last hour, at most 500 (the oldest go first).

### `GET /v1/alerts?include_resolved=0|1&limit=&offset=`
Open alerts first (urgent before normal, newest first); with `include_resolved=1`, alerts resolved in
the last 7 days follow, newest first. `limit` 1 to 200 (default 100).
```json
{"generated_at": 1797606000.0, "total": 1, "open_count": 1, "limit": 100, "offset": 0,
 "alerts": [{"id": "linux:missed_job:sensitive-morning", "key": ["linux", "missed_job", "sensitive-morning"],
   "server": "linux", "kind": "missed_job", "subject": "sensitive-morning", "severity": "urgent",
   "opened_at": 1797605100.0, "last_pushed_at": 1797606000.0, "push_count": 1,
   "resolved_at": null, "resolution_note": null, "acknowledged_by": "Mac", "open": true,
   "text": "sensitive-morning did not run on time", "department": "workshop"}]}
```
`id` is `server:kind:subject`; percent-encode it when it goes in a path. `kind` is one of plan
section 3's list. `severity`: `urgent` or `normal`. `text` is the one filtered line the push used (never
pane contents); secret-looking words in it are shown as `[hidden]` (FX3, SR1 F8). `resolution_note` is e.g. `"ran late"` when a missed job turned up late.

### `POST /v1/alerts/<id>/ack`
Read-write mode only (404 when read-only). No request body. Silences the reminder and records `acknowledged_by` = the caller's
device name. The audit line (`event: alert.ack`, with device and alert id) is written **before** the
alert changes; if it cannot be written nothing changes and the answer is 503.
```json
{"acknowledged": true, "already": false, "alert": { "...Alert...": "" }}
```
`already: true` (and no change, no new audit line) when someone acknowledged it earlier; the first
device stays. Errors: 404 unknown alert, 409 `{"error":"not open"}` if it has resolved, 400 for a
malformed id (`field: "key"`), 403 with an `Origin` header. The audit line carries the alert's
`department_id` (null for alerts with no department, e.g. usage).

### `GET /v1/journal?limit=&offset=`
```json
{"today": "2026-12-18", "total": 2, "limit": 60, "offset": 0, "days": ["2026-12-18", "2026-12-10"]}
```
Today first (always listed: its page is built on demand), then the days that have a stored
page, newest first. `limit` 1 to 400 (default 60). `today` is the bridge's local date.

### `GET /v1/journal/<YYYY-MM-DD>`
```json
{"date": "2026-12-18", "today": true, "markdown": "# Journal, 2026-12-18 (Friday), so far\n\n## What each department did\n..."}
```
Today is built in memory on demand and cached for 60 s, so it can be up to a minute old. It is
stored on disk only by the 23:55 local run. A past day is the stored page. 404 when a past day
has no page, 400 (`field: "date"`) for a malformed or impossible date. The page is Markdown of
about 350 words at most and never contains pane or transcript text. No GET writes anything.

### `GET /v1/devices`
```json
{"devices": [{"name": "Mac", "last_seen": 1797606000.0}, {"name": "iPhone", "last_seen": null}]}
```
Names from the device list and when each last made a successful request (from memory, seeded from
the audit log at start; `null` if never seen). Vpn node ids are never returned. Sorted by name.
A `problem` string is added if the device list cannot be read.

## 3. Types

All fields are always present unless marked optional; `null` is allowed where shown.

**Server** (`/v1/state.server`, and in stream messages): `id` string, `name` string, `bridge_url`
string|null, `bridge_host` string|null, `herdr_version` string|null, `protocol` int|null,
`capabilities` object, `reachable` bool, `last_seen` number|null, `load_note` string|null
(for example `"Godot running"`; null on the Linux server).

**Workspace**: `server_id`, `workspace_id`, `label` strings; `number` int|null; `herdr_status`
(`idle|working|blocked|done|unknown`); `pane_count`, `tab_count` ints; `focused` bool;
`department_id` string|null.

**Session**: `server_id`, `terminal_id`, `pane_id`, `tab_id`, `workspace_id` strings; `agent`
string|null (for example `claude`), `name`, `terminal_title` (secret-looking words shown as `[hidden]`),
`cwd`, `foreground_cwd` string|null;
`herdr_status` (as above); `agent_session` string|null (Claude session UUID); `state_change_seq`,
`completion_seq` int|null; `revision` int; `last_output_at` number|null; `prompt_card` PromptCard|null;
`suggestion_suspected` bool|null; `last_sent` string|null (the secret-cut first line of the last
input this bridge sent to the pane, from the audit log: the text, `keys: esc`, or `approved: 1`);
`last_sent_at` number|null;
`department_id` string|null; `paused_banner` bool (the usage pause flag is set and this is an
agent session: show "new work paused"); derived: `state` (`gone|blocked_approval|waiting|stalled|working|done|idle`),
`may_be_waiting` bool (heuristic: shown as "may be waiting", never alerts), `idle_question_shaped` bool,
`duplicate` bool, `stale` bool, `stale_age_s` number|null.

**PromptCard**: `kind` (`permission|question`), `title` string, `text` string (the parsed prompt, as shown
on screen), `options` array of `{"key": string, "label": string, "selected": bool}`, `prompt_hash`
string (SHA-256; ignores which option is highlighted), `secret_suspected` bool. Secret-looking words
in `text`, `title` and option labels are shown as `[hidden]` (a line that only looks secret as a
whole is hidden entirely) and `secret_suspected` is true; `prompt_hash` is still the hash of the
raw prompt, so sending it back to `/v1/approve` works.

**Department**: see `/v1/state.departments`. **Alert**, **Job**, **Fire**, **WaitingItem**, **Usage**,
**Graph**, **BriefCard**: see their routes.

## 4. WebSocket stream: `GET /v1/stream` (version 1)

Live state and read-only terminal views. Enabled when the bridge runs `serve` (it is wired in
`app.py`). Source: `streaming.py`, `websocket.py` (RFC 6455, standard library).

**Gate.** The upgrade goes through the same access decision as every request, and gets an audit line
(`event: stream.upgrade`, status 101) before the 101 is sent. Devices only: peers get 403. A request
with an `Origin` header gets 403. The device is re-checked every 60 s and the socket is closed (1008) if it
was removed. Opens, refused ops (the first 5) and the close are audited too. A `Sec-WebSocket-Version`
other than 13 gives 426. If the audit line cannot be written: 503.

**Server messages** are JSON text frames, each with `"v":1` and a `"type"`:

| type | fields |
|---|---|
| `snapshot` | `counter`, `ts`, `read_only` (bool: the bridge's read-only switch, the same value as `/v1/state`; it changes only at a bridge restart, which drops every socket, so the reconnect's snapshot carries the new value), `server` (Server), `workspaces` (Workspace[]), `sessions` (Session[] with derived state and department_id). On connect and on `resnapshot`. |
| `changes` | `counter`, `ts`, `sessions` (changed only), `removed` (terminal ids), optional `server`, `workspaces` |
| `heartbeat` | `counter`, `ts`; after 15 s without any other message |
| `pong` | `id` (echoed) |
| `stream_opened` | `terminal_id`, `cols`, `rows`, `mode` |
| `frame` | `terminal_id`, `seq`, `full`, `cols`, `rows`, `mode`, `encoding` (`ansi`), `bytes` (base64 VT) |
| `resync` | `terminal_id`: frames were dropped for this socket; wait for the next full frame |
| `stream_mode` | `terminal_id`, `mode`, `reason` |
| `stream_closed` | `terminal_id`, `reason` (`closed by client`, `terminal closed`, `terminal gone`) |
| `flow` | **optional** (FL1): `id`, `at`, `from`, `to`, `kind`, `source`, as in `GET /v1/flow`; no text |
| `error` | `code`, `message`, optional `op`, `terminal_id` |

**Unknown types.** A client must ignore any server message whose `type` it does not know. `flow` is
optional in this sense: a client that does not use it ignores it. Every connected stream socket gets
each new flow event (live only, no replay; backfill with `GET /v1/flow?since=`). Flow messages are
droppable: they are refused first when a socket is backed up (below), never block a `changes` or
`frame`, are not retried when dropped, and are limited to 20 a second per socket (extra events in
that second are dropped).

`mode` is `observe` (`herdr terminal session observe`, deltas) or `fallback` (`pane.read visible ansi`
once a second, every frame full). `seq` is the bridge's per-terminal number and keeps counting across
observer restarts. Client rule: apply a `full` frame, then deltas in `seq` order; on a gap or a
`resync`, drop the screen until the next `full` frame.

Example `snapshot` (real shape; `sessions` shortened to the identity fields, every session
carries **all** the Session fields of section 3, including `server_id`; the full JSON of every
message is dumped by `tools/dump_contract_fixtures.py` and decoded by the Kit's tests):
```json
{"v":1,"type":"snapshot","counter":6,"ts":1797606000.0,"read_only":true,
 "server":{"id":"linux","name":"linux","bridge_url":null,"bridge_host":null,"herdr_version":"0.9.5",
           "protocol":22,"capabilities":{},"reachable":true,"last_seen":1797606000.0,"load_note":null},
 "workspaces":[{"server_id":"linux","workspace_id":"w1","label":"workshop","number":1,
                "herdr_status":"working","pane_count":2,"tab_count":1,"focused":true,
                "department_id":"workshop"}],
 "sessions":[{"server_id":"linux","terminal_id":"term_aaa1","pane_id":"w1:p1","state":"working",
              "herdr_status":"working","department_id":"workshop", "...": "the rest of Session"}]}
```
A `changes` message always carries `server` as well (in practice, not only "optional"); `workspaces`
is present when they changed. `counter` and `ts` are on `snapshot`, `changes` and `heartbeat`.

**Client ops** (JSON text): `{"op":"open","terminal_id":"...","cols":120,"rows":40}`,
`{"op":"close","terminal_id":"..."}`, `{"op":"ping","id":"..."}`, `{"op":"resnapshot"}`. Nothing else:
any other op (there is no input of any kind) is an `error` (`unknown_op`) and is audited; 20 refused
ops close the socket. Error codes: `bad_op`, `unknown_op`, `bad_request`, `unknown_terminal`,
`terminal_gone`, `not_open`, `too_many_streams`, `device_busy`, `server_busy`, `too_many_sockets`,
`unavailable`.

**Limits.** cols 20 to 500, rows 5 to 200 (clamped). 4 open terminals per socket, 12 observers in
total; one observer per (terminal, size), shared by every socket watching it, stopped when the last
one leaves. **Per device** (SR1 F12; the device name, else the node): at most 4 stream sockets (a
fifth gets `error` `too_many_sockets`, then close 1013, audited `stream.refused`; retry after closing
one) and at most 6 distinct observers watched by that device's sockets (`open` → `error`
`device_busy`; joining a view the device already watches is free). Client messages at most 64 KiB. Ping every 20 s; a peer silent for 60 s is dropped.
Backpressure: `flow` messages are dropped first; frames for a socket with more than 256 KiB queued are dropped and the socket gets one
`resync`; anything past 4 MiB queued closes it (1008). Close codes: 1000 normal, 1001 server shutting
down, 1008 policy (device removed or too slow), 1013 too many sockets for this device.

**Observer health.** An observer that exits, prints garbage, never sends its first frame, or stays silent
for 30 s while the pane's `revision` moved is restarted (backoff 1, 2, 4 s). After 3 failures in 5
minutes that terminal switches to the fallback until it is closed. An idle pane's silence is normal.

## 5. Control (C1): typing, keys, approvals

Read-write mode only: in read-only mode none of these routes exists (404) and no input client is
even constructed.

Source: `console_bridge/control.py` (tiers, pending, compare-and-send, audit) and
`herdr_input.py` (the only herdr client that can send input: `pane.send_text`, `pane.send_keys`,
`agent.prompt`, nothing else). Plan sections 4 and 8. The WebSocket stays read-only.

**Every control request** must be a `POST` with `Content-Type: application/json`, no `Origin`
header (403), at most 32 KiB, and only the keys listed (an unknown key is `400` with `field`).
Devices only; peer servers and anything else get the usual 403.

### Tiers (decided by the bridge from a fresh read of the pane; the request can't choose)
| tier | what | confirm |
|---|---|---|
| `"1"` | text to an **idle or done agent** pane (sent with `agent.prompt`) | none: sent at once (200) |
| `"2"` | approving a prompt; any key to an agent pane | two-step |
| `"3"` | any text or key to a **plain shell** pane (no agent) | two-step + typed name: the pane's **workspace label** |
| `"3T"` | anything in a **sensitive** department (mapping `sensitive: true`, matched by workspace label, `cwd` or `foreground_cwd`), any pane | two-step + typed name (agent pane: the department **name**; shell pane: the workspace label) + not before 5 s; a push after the send |

Refused (409 unless shown): a pane not on this server (`unknown_pane`, 404); a pane in no
department (`unknown_department`); text to an agent that is `blocked` (`agent_blocked`: answer
the prompt) or `working`/`unknown` (`agent_busy`); approving a pane that is not an agent
(`not_agent`) or not blocked (`not_blocked`). Typed names compare without case and surrounding
spaces. Text to a shell pane is sent with `pane.send_text` followed by the `enter` key.

### `POST /v1/input/text`  `{"terminal_id": "...", "text": "..."}`
`text`: 1 to 4000 characters, no control characters except newline and tab. Text that looks like a
secret (the shared filter: private keys, `sk-ant`, `tskey`, `glpat`, tokens, `password=`, long
token-like runs, ...) is refused **before anything else** with `422 {"code":"secret_text"}`.

### `POST /v1/input/keys`  `{"terminal_id": "...", "keys": ["esc"]}`
1 to 8 keys from: `esc`, `ctrl+c`, `tab`, `shift+tab`, `up`, `down`, `left`, `right`, `enter`,
`0` to `9`. Always at least Tier 2. **While the agent is `blocked`** (showing a prompt), only
`esc` and `ctrl+c` are taken: any other key could answer the prompt, which is an approval, so it is
refused with `409 {"code":"use_approve"}` (no pending, nothing sent; SR1 F2). Use `POST /v1/approve`
(prompt hash bound, 3 a minute). The same check runs again at the confirm, so a key pending made
while the agent was idle is refused if a prompt is up by then. This is the v1 rule
(plan 14.28): keys bound to a prompt's hash are a possible later change, not v1.

### `POST /v1/approve`  `{"terminal_id": "...", "option": "1", "prompt_hash": "<card's prompt_hash>"}`
The bridge reads the pane's detection buffer now. Refused when the prompt can't be parsed
(`unparseable_prompt`: show "Open terminal" only), when the hash differs (`prompt_changed`; the
body carries the new `prompt_card`, masked), or when the option is not on the prompt
(`unknown_option`). Sends the option's digit with `pane.send_keys` after the confirm.

### The pending answer (Tier 2, 3, 3T): `202`
```json
{"pending": {"id": "<random>", "hash": "<sha256>", "tier": "2", "action": "approve",
  "server_id": "linux", "terminal_id": "term_bbb1", "created_at": 1797606000.0,
  "expires_at": 1797606060.0, "confirm_not_before": 1797606000.0, "typed_name_required": false,
  "department_id": "research", "workspace_label": "research",
  "option": "1", "prompt_text": "Bash command\n...", "prompt_hash": "<sha256>"}}
```
`text` (secret-cut) or `keys` appear instead of `option`/`prompt_*` for the other actions.
`hash` = SHA-256 of the JSON array `[action, server_id, terminal_id, text|keys|option,
prompt_hash or ""]`. Show the sheet (exact text or keys, or the prompt), run Face ID / Touch ID,
then confirm. For 3T, enable Confirm at `confirm_not_before` (5 s). `created_at`, `expires_at` and
`confirm_not_before` are wall-clock times for display; the bridge measures the 60 s, the 5 s and the
rate-limit windows on its monotonic clock (SR1 F10), so a clock step can't shorten or stretch them.

### `POST /v1/confirm`  `{"id": "...", "hash": "...", "typed_name": "..."}`
Accepted only from the **same vpn node** that made the request, within 60 s, **once**, with
the matching `hash`, the typed name for 3/3T and, for 3T, not before 5 s. Any attempt from the
owning node uses the pending up, right or wrong (start again). A pending of another node is
answered exactly like an unknown id and is left alone. Codes: `no_such_pending` 404, `expired`
410, `hash_mismatch`, `typed_name_wrong`, `too_early` 409. Then **compare-and-send**: the pane is
read again; if its status, agent, pane id, workspace or tier changed (`state_changed`), it is gone
(`pane_gone`) or, for approvals, the prompt hash changed (`prompt_changed`), nothing is sent.

### Sent: `200`
`{"sent": true, "tier": "2", "action": "keys", "terminal_id": "...", "pending_id": "...|null",
"note": "admitted to herdr's queue; watch the pane's revision"}`. herdr acknowledges admission to its
queue, not execution: watch the pane. If herdr answers with an error: `409 herdr_refused` (or
`agent_blocked`); if it can't be reached or doesn't answer: `502 herdr_unavailable` (the input may
or may not have been admitted: read the pane before retrying).

### `GET /v1/pending`
This device's open pendings (same vpn node), oldest first:
`{"generated_at": ..., "total": 1, "pending": [ ...as above... ]}`. Pendings live only in the
bridge's memory: a restart drops them all.

### `POST /v1/pending/<id>/cancel`  `{"hash": "<the pending's hash>"}`
Drops one of this device's pendings (the app's Cancel on the confirm sheet), so it no longer waits
out its 60 s or holds one of the 10 slots. It **only removes**: nothing is sent to herdr or a pane
and no lifecycle step runs. Works for every pending kind (text, keys, approve, start/stop; tiers 2,
3 and 3T, with no 5 s wait). Same rules as `POST /v1/confirm`, checked under the same lock:
- Same vpn node only. Another node's pending, an unknown id or a malformed id (anything but
  1 to 64 of `A-Z a-z 0-9 _ -`) is `404 no_such_pending`, worded exactly as for confirm, and the
  pending is left alone.
- Already past 60 s: `410 expired` (and dropped, with its `expired` audit line).
- `hash` must match (constant-time compare). A mismatch is `409 hash_mismatch` and, unlike a
  confirm, **leaves the pending alone**: it can still be confirmed or cancelled, and expires at 60 s.
- Body: exactly `{"hash": "..."}`. An unknown key is `400 {"error":"bad request","field":"<key>"}`;
  a missing or non-string `hash` is `400 {"error":"refused","code":"bad_request",...}`.
- Not an input: it doesn't count toward the 30 a minute or the 3 approvals a minute.

Success: the `cancelled` audit line is written first, then the pending is removed:
`200 {"cancelled": true, "pending_id": "<id>"}`. A second cancel of the same id is `404`.
Refusals use the usual shape, e.g.
`404 {"error":"refused","code":"no_such_pending","message":"no such pending action"}`,
`410 {"error":"refused","code":"expired","message":"the confirmation window (60 s) has passed"}`,
`409 {"error":"refused","code":"hash_mismatch","message":"the hash does not match the pending action"}`.
If the audit line can't be written: `503 {"error":"unavailable"}` and the pending stays.

### Limits
30 inputs a minute per device (text, keys and approvals all count) and 3 approvals a minute per
device: `429 {"error":"refused","code":"rate_limited","message":"at most 3 approvals a minute","retry_after":35}`
plus a `Retry-After: 35` header. `retry_after` is whole seconds, at least 1: the time until the
rate window lets this device's next request in (on the bridge's monotonic clock). Header and body
carry the same value. The waiting-answer (section 8) and lifecycle (section 9) 429s carry both
too. At most 10 open pendings per device (`too_many_pending`, a 429 without `retry_after`: it
clears when a pending is confirmed, cancelled or expires, not after a fixed time).

### Audit (plan section 8)
Each step writes a line (`event: "control"`) **before** acting: the request (`result: received`),
`refused` (with `code`), `pending`, `sending` (then `sent` or `failed` after herdr answers),
`expired`, `cancelled` (PC1: written before the pending is removed; carries `pending_id`,
`pending_action`, `tier` and the pending's text/keys/option or masked argv), and `sensitive_push`
(`pushed`/`push_failed`). Fields: `ts`, `device`, `node`, `user`,
`action` (`text`, `keys`, `approve`, `confirm`, `cancel`, `expire`), `server`, `workspace`, `terminal_id`,
`pane_id`, `text` (secret-cut) or `keys` or `option`, `prompt_text` (secret-cut) and
`prompt_hash` for approvals, `tier`, `pending_id`, `result`, and `department_id` (the pane's
department; `null` on the first `received` line, which is written before the pane is read, and on
lines that never get as far as a pane). If a line before acting can't be written, the answer is
`503` and nothing is sent.

Inside the bridge, `Controller.request(..., tier1_only=True)` refuses with `409 not_tier1` (no
pending is created) when the tier comes out above 1, and `department="<id>"` refuses with `409
other_department` (nothing sent) unless the pane's department, read fresh, is that id; the waiting
answer's "tell the session" uses both (section 8).

### Sensitive push
After a 3T send, the notifier sends "Sensitive action sent" with
`<device> sent to <workspace> <pane_id>: <first line>` (strict push filter; a secret-looking first
line becomes `(text hidden)`).

## 6. Transcript search (X1)

The bridge keeps a full-text index (SQLite FTS5) of this server's Claude Code transcripts
(`transcripts_root`, default `~/.claude/projects`) in `<state_dir>/search/index.db` (folder 0700,
file 0600). A thread brings it up to date every 45 s (cheap when nothing changed). Only user and
assistant text is indexed: tool calls, tool results, thinking and system wrappers never are, and
lines that look secret are dropped before indexing. Rows older than `search_retention_days`
(default 90) are deleted at every update. A message's department comes from the transcript's
`cwd` through `departments.json`, and rows are re-tagged when that file changes.

### `GET /v1/search?q=&department=&session=&from=&to=&role=&cursor=&limit=`
Tier 0. Both modes.
```json
{"generated_at": 1797606000.0, "hits": [
  {"session_id": "aaaaaaaa-1111-2222-3333-444444444444", "department": "workshop",
   "time": "2026-12-18T17:00:02Z", "ts": 1797602402.0, "role": "user", "subagent": false,
   "agent_id": null, "snippet": "zebra three", "server": "linux"}],
 "hidden": 0, "total": 3, "offset": 0, "limit": 2, "next_offset": 2, "truncated": false,
 "indexed_at": "2026-12-18T18:00:00Z", "cursor": "0", "next_cursor": "2",
 "filter": {"q_terms": 1, "department": null, "session": null, "role": null, "from": null, "to": null}}
```
- `q`: words only (at most 12, the first 200 characters); every word must match. Search syntax
  (operators, quotes, `*`, `NEAR`) is not available and can't be injected. An empty `q` returns
  no hits.
- Filters: `department` (id), `session` (a session id), `role` (`user` or `assistant`), `from` /
  `to` (`YYYY-MM-DD`, ISO 8601 or epoch seconds; a date-only `to` includes that whole day).
- Newest first. `limit` 1 to 50 (default 20). Paging: pass `next_cursor` back as `cursor`
  (`null` on the last page). At most 5000 matches are examined (`truncated: true` beyond).
- Every hit's whole message and its snippet pass the shared secret filter at read time too; a hit
  that fails is not returned and is counted in `hidden`.
- **Rate limit:** 30 searches a minute per device → `429 {"error":"rate_limited","retry_after":s}`.
- **Logging:** only an aggregate count per device per day (`<state_dir>/search/query-counts.json`:
  searches and rate-limited searches). The query text is never stored or audited (the request's
  audit line has the path without the query string).
- 400 `field`: `cursor`, `limit`, `session`, `role`, `from`, `to` or `q`.

### `GET /v1/transcripts/<session_id>?subagents=0|1&before=&after=&limit=`
Tier 1 read. Both modes. Opens one **page** of a session's transcript (from the source file, not
the index), oldest message first within the page.
```json
{"generated_at": 1797606000.0, "session_id": "aaaaaaaa-1111-2222-3333-444444444444",
 "department": "workshop", "server": "linux", "hidden_lines": 1, "older_messages_cut": 0,
 "limit": 200, "before_cursor": "c1.eyJtIjoxMjM0NX0", "after_cursor": "c1.eyJtIjo5ODc2NX0",
 "partial": false, "subagent_files_skipped": 0,
 "messages": [{"time": "2026-12-18T17:00:00Z", "ts": 1797602400.0, "role": "user",
               "agent_id": null, "subagent": false, "text": "find the zebra"}]}
```
- **Paging (FX3, SR1 F5).** Without a cursor: the newest page. Pass `before_cursor` back as `before`
  for the page before it (older); `before_cursor` is `null` once the start (or the retention
  window) is reached. Pass `after_cursor` back as `after` for newer messages, including those
  written since (poll it to follow a live session; an empty page means nothing new yet). Give
  `before` or `after`, not both. Cursors are opaque strings (`c1.` + base64url, at most 8192
  characters); don't build or edit them.
- **Bounded:** `limit` 1 to 500 messages (default 200), and each request reads at most about 8 MiB
  of the files, whatever their size. `partial: true` means the byte cap ended the page early;
  keep paging. Lines over 1 MiB (tool output, images) are skipped without being held.
  `subagents=1` merges at most 32 sub-agent files (the most recently changed; the rest are
  counted in `subagent_files_skipped`), in time order with the main file's messages.
- **Rate limit:** 10 requests (opens and pages) a minute per device. Over it, no audit line and no
  data: `429 {"error":"rate_limited","retry_after":s}` with a `Retry-After` header (whole seconds,
  rounded up, at least 1).
- 400 `field`: `limit` (not an integer 1 to 500), `before` (both cursors given, or a bad `before`
  cursor), `after` (a bad `after` cursor), `subagents`, or `session_id`.
- Every line that looks secret is replaced by `[line hidden]` (counted in `hidden_lines`, per
  page). Each line is also tested joined with the next, so a token wrapped across two lines hides
  both (FX3, SR1 F8).
- **Audited first:** a `transcript_open` line (`event` and `action` `transcript_open`, `session`,
  `device`, `server`, `department`, `department_id`, `tier: 1`, `result` `opened` / `not_found` /
  `not_available`, `page` `first` / `before` / `after`) is written for every page before anything
  is returned; if it can't be written: 503, no data.
- **Retention:** only messages inside the retention window are returned (judged by the messages'
  timestamps, not the file's). A session with nothing inside it: `410
  {"error":"older_than_retention","retention_days":90}`. A session that spans the boundary opens
  without its older messages; `older_messages_cut` counts the older messages met on this page.
- 400 `field: "session_id"` for a malformed id (`[A-Za-z0-9][A-Za-z0-9_-]{0,127}`; no audit line);
  404 for an unknown session (audited as `not_found`).

## 7. Audit view (A1)

Both modes (they are reads; an export writes its own audit line). Devices only. Reads
`<audit_dir>/YYYY-MM.jsonl`. Every text field in a row passes the shared secret filter again (a
secret-looking word becomes `[hidden]`), except `hash`, `prompt_hash`, `pending_id` and `argv_hash` when their
value has exactly an id's shape (hex digest, or a URL-safe random id) and matches no known token
prefix.

### `GET /v1/audit`
Newest first, one page per call. Query (all optional; repeat a name for "any of"): `device`,
`server`, `department`, `session` (= `terminal_id`), `action`, `tier`, `result` (exact match),
`since`, `until` (`YYYY-MM-DD` or ISO 8601; a date-only `until` covers that whole day; naive times
are UTC), `limit` (default 100, capped at 500), `cursor` (from `next_cursor`).
`department` matches `department_id` (or `department`): control, lifecycle, waiting, ack and
transcript lines carry `department_id`. `server` matches `server` (or `server_id`). Only the month
files the date range can touch are read.

200: `{"rows": [<audit record>...], "count": n, "next_cursor": "2026-12:4096" | null,
"malformed_skipped": n, "limit": n, "max_page": 500, "filter": {...}, "server_id": "linux"}`.
Paging is stable while lines are appended (the cursor is a file position; new lines sit after it).
400: `{"error":"bad request","field":"since|until|cursor|limit"}`.

### `GET /v1/audit/export?format=csv|json&<same filters>`
Up to 10 000 rows, newest first. Before any data is returned an `audit_export` line is written
(`device`, `node`, `user`, `server`, `format`, `filter`, `row_count`, `truncated`); if that write
fails: `503 {"error":"unavailable"}` and no data. A bad or missing `format` is `400`
(`field: "format"`) and writes nothing.
200 (json): `{"format":"json","row_count":n,"truncated":bool,"max_rows":10000,
"malformed_skipped":n,"filter":{...},"server_id":"linux","rows":[...]}`.
200 (csv): the same keys, but `"content"` (the CSV text, CRLF line ends, header first) and
`"filename"` instead of `rows`; the app saves `content` to a file. Columns: ts, event, device,
server, department, terminal_id, action, tier, result, code, text, keys, option, prompt_text,
pending_id, method, path, status, reason. A cell starting with `=`, `+`, `-`, `@`, tab or CR gets a
leading `'`.

## 8. Answering a waiting item (C4)

Read-write mode only.

### `POST /v1/waiting/<id>/answer`  `{"answer": "A", "tell_session": false, "expected_status": "open"}`
Tier 1: no pending step. Devices only; `Origin` → 403 (audited); `Content-Type: application/json`
(415); at most 16 KiB (413); unknown keys 400.
- `answer` (required): one line, at most 1000 characters, no control characters, no `#` at the
  start or after a space. Secret-looking text → `422 secret_text`. If the item has `options`, the
  answer must be one of them (exact, else a unique case-insensitive match, stored in the option's
  spelling) unless its front matter has `free_text: true`.
- `tell_session` (default false): also send `Owner answered <id>: <answer>` to the asking
  session, as Tier 1 only (C1's `tier1_only`), and only when that session's pane is in the item's
  `from` department (SR1 F7: the waiting file is agent-written; checked here and again in C1).
- `expected_status` (default and only value `"open"`): compare-and-set.
- `<id>` is the item's `id` as `GET /v1/waiting` shows it (`[A-Za-z0-9][A-Za-z0-9._-]{0,127}`, no
  `..`), matched only against files in the waiting folder (front-matter `id:`, else `<id>.md`).
  Symlinks, non-regular files and paths outside the folder are refused.

200:
```json
{"answered": true,
 "item": {"id": "...", "status": "answered", "kind": "decision", "from": "workshop",
          "session": "linux/term_...", "created": 1797438300.0, "options": ["A", "B"],
          "free_text": false, "answer": "A", "answered_at": "2026-12-18T10:00:00-05:00",
          "answered_by": "iPhone"},
 "tell": null}
```
With `tell_session: true`, `tell` is `{"requested": true, "sent": bool, "code": null|"...",
"message": "...", "terminal_id": "...", "session": "..."}`. **The answer is saved whether or not
the prompt is sent.** `code` when not sent: `no_session`, `other_server`, `bad_session`,
`unknown_pane`, `shell_pane` (Tier 3), `sensitive_pane` (3T), `other_department` (the pane is not in
the item's `from` department: the prompt was not sent), C1's `agent_busy`, `agent_blocked`,
`unknown_department`, `needs_confirmation` (the pane changed between this route's check and C1's
read so it would need a confirmation: nothing was sent and **no pending was created**), or C1's
own refusals (`rate_limited`, `state_changed`, `herdr_refused`, `herdr_unavailable`, ...).

Errors `{"error":"refused","code","message"}`: 400 `bad_id`, `bad_request`, `bad_answer`
(+`field`); 404 `not_found`; 409 `not_open` (+`status`), `changed`, `symlink`,
`not_regular_file`, `outside_folder`, `duplicate_id`, `malformed`, `too_large`; 422
`not_an_option` (+`options`), `secret_text`; 429 `rate_limited` (30 answers a minute per device; +`retry_after` and a `Retry-After` header,
as in section 5's Limits);
503 `{"error":"unavailable"}` (audit line not written; nothing written).

**The write** changes only `status: answered`, `answer`, `answered_at` (ISO 8601 with offset) and
`answered_by` (device name); every other byte stays. Temp file in the same folder, same mode,
fsync, `os.replace`, after re-reading the file (changed bytes → 409 `changed`).

**Audit** (`event: "waiting"`, `action: "waiting_answer"`, with `device`, `node`, `user`,
`server`, `item`, `file`, `answer` secret-cut, `department_id` = the item's `from`; null on the
first line, written before the file is read): `received`, then `refused` or `answering` (before
the write; failure → 503), then `answered` or `failed`. A prompt not sent writes
`action: "waiting_tell", result: "not_sent"` with its `code`; a sent one shows as C1's lines.

There is no withdraw route: withdrawing stays with the asking department (it edits its file).

### `POST /v1/waiting/<id>/seen`
Read-write mode only (404 when read-only). No request body. Records that a device has looked at the
item: the **first** device and time stay. Like the alert ack: `Origin` header → 403; the audit line
(`event: waiting.seen`, `action: waiting_seen`, with `device`, `node` and `item`) is written **before**
the state file; if it cannot be written nothing changes and the answer is 503. No rate limit (the ack has none).
```json
{"seen": true, "already": false, "seen_at": 1797590000.0, "seen_by": "iPhone"}
```
`already: true` (no change, no new audit line) on every later call; it returns the first device's
`seen_at` and `seen_by`. An unknown, answered or withdrawn id, or a malformed one →
404 `{"error":"refused","code":"not_found","message":"..."}`.
Stored in `<state_dir>/waiting-seen.json` (`{"items": {id: {"seen_at", "seen_by"}}}`), written
atomically under a lock; never in `agents/waiting/*.md`. Entries whose item is gone are dropped
after 30 days.

## 9. Starting and stopping (C3)

Read-write mode only. Plan sections 3, 6, 8; decisions 14.4 and 14.9.

| Route | Action | Tier |
|---|---|---|
| `POST /v1/departments/<id>/start` | runs the department's `start` recipe | 3 (3T for a sensitive department) |
| `POST /v1/departments/<id>/stop` | runs the department's `stop` recipe | 3 (3T) |
| `POST /v1/sessions/<terminal_id>/stop` | sends the fixed prompt `/exit` to that agent pane | 2 (3T if the pane is placed in a sensitive department by label, cwd or foreground cwd) |

Devices only; `Origin` → 403 (audited, `code: browser_origin`); `Content-Type: application/json`
(415); body at most 1 KiB (413) and exactly `{}` (any key → 400). There is no route to start one
session: a department's `start` recipe does it. No pane is ever closed.

**Answer: `202 {"pending": {...}}`**: C1's pending object (`terminal_id` is `""` for departments)
plus `argv` (the argv that will run, `~` expanded; for display, an item that looks secret, alone or
joined to the item before it as `--name=value`, is shown as `[hidden]`; the `hash` is of the
raw argv, so confirm it unchanged) or `text` (`"/exit"`). Listed in
`GET /v1/pending`. **Confirm** with `POST /v1/confirm {"id", "hash", "typed_name"}` under C1's
rules (same node, 60 s, once, hash, typed department **name** for 3/3T, 5 s wait for 3T); every
guard is checked again.

Confirm answers: recipe exit 0 → `200 {"done": true, "action", "department_id", "tier",
"pending_id", "result": "done", "exit_code": 0, "output_first_line"}`; non-zero exit or could not
start → `502 recipe_failed` (same fields); timeout → `504 recipe_timeout` (process group killed);
session stop → `200 {"sent": true, "action": "session_stop", "terminal_id", "tier",
"pending_id", "note"}`.

Refusals: 400 `bad_request`; 404 `unknown_department`, `unknown_pane`; 409 `wrong_server`,
`no_recipe`, `recipe_not_argv` (a string recipe is never run), `recipe_refused` (herdr's never
list), `no_folder`, `paused` (start only, while the usage pause flag exists), `duplicate` (start
only: a live agent session, `live_terminal_ids`, unless `allow_multiple`), `not_agent`,
`agent_busy`, `agent_blocked` (session stop needs an idle/done agent: Esc it first),
`state_changed`, `pane_gone`, `busy` (a run of this department is in progress); C1's confirm
codes; 429 `rate_limited` (+`retry_after` and a `Retry-After` header, as in section 5's Limits),
`too_many_pending`; 502 `herdr_unavailable`; 503 audit line failed.

**Limits (C3's choice, kept):** 6 lifecycle requests a minute per device; at most 10 open pendings
per device (shared with control); one run per department at a time; recipe timeout 60 s by
default (`timeout_s` 1 to 300 per recipe).

**Recipes** live only in the server's `~/.config/agent-console/departments.json`: an argv list, or
`{"argv": [...], "allow_multiple": false, "timeout_s": 60}`. `shell=False`; `cwd` =
`<agents_root>/<basename(folder)>`; stdin closed; own process group; environment only `PATH`,
`HOME`, `LANG=C.UTF-8`, `USER`, `LOGNAME`; only a leading `~` is expanded; nothing from the
request is ever put into argv. Output is read in chunks and only the first 64 KiB is kept (the
rest is read and dropped, so a chatty recipe can't grow the bridge's memory; SR1 F13); on timeout
the recipe's whole process group is killed. The first non-empty line, secret-cut, goes into the
audit line and the answer.

**Daemons in recipes (plan 14.27).** When a recipe's main
process exits, anything left in its process group that still holds the output pipe is killed after
5 s. So a recipe that starts a daemon must detach the daemon's output, for example
`setsid some-daemon >/dev/null 2>&1 < /dev/null &` inside the recipe's script, or redirect the output
to a log file. A daemon that keeps the pipe open is killed with the recipe.

**Audit** (`event: "lifecycle"`, `department_id` on every line, `null` only before a session
stop's pane is read): `action` `department_start`, `department_stop`, `session_stop`,
`sensitive_push`; `result` `received`, `refused` (+`code`), `pending` (+`pending_id`, `tier`, `argv`
or `text`, `cwd`), `running` / `sending` (**before acting**), then `done`, `failed`, `timeout` or
`sent`. A 3T action sends "Sensitive lifecycle action" through the notifier after the run.

**Masking and matching (plan 14.29).** Lifecycle audit lines (`pending`, the confirm refusals, `running`, and `done` / `failed` / `timeout`) record `argv` with secret-looking items masked, the same masking as `/v1/pending`. Each such line also carries `argv_hash`: the SHA-256 hex of the raw argv as run (after a leading `~` is expanded), computed over `json.dumps(argv, separators=(",", ":"), ensure_ascii=False)` encoded as UTF-8. Use it to match a line to its recipe in `departments.json`. The command that runs is always the raw argv, and `/v1/audit` and the export keep `argv_hash` intact.

## 10. Read-only mode and the write-route list

`bridge.json`: `"read_only": true` (the default when the key is absent) or `false`.

| mode | routes |
|---|---|
| read-only | `GET /health`, `/v1/whoami`, `/v1/state`, `/v1/jobs`, `/v1/waiting`, `/v1/usage`, `/v1/usage/history`, `/v1/graph`, `/v1/kanban`, `/v1/alerts`, `/v1/journal`, `/v1/journal/<date>`, `/v1/devices`, `/v1/audit`, `/v1/audit/export`, `/v1/search`, `/v1/transcripts/<session_id>`, the stream `/v1/stream` |
| read-write | all of the above, plus exactly these write routes |

The complete write-route list (a test fails if any other non-GET route appears):

```
POST /v1/input/text            POST /v1/input/keys            POST /v1/approve
POST /v1/confirm               GET  /v1/pending               POST /v1/pending/<id>/cancel
POST /v1/departments/<id>/start        POST /v1/departments/<id>/stop
POST /v1/sessions/<terminal_id>/stop
POST /v1/waiting/<id>/answer   POST /v1/waiting/<id>/seen
POST /v1/alerts/<key>/ack
```

In read-only mode these are simply not registered (404; with an `Origin` header the front door answers 403 first), no control
or lifecycle object is built, and `last_sent` on sessions still shows what the audit log recorded.
The watcher, journal, search index, peer checks and pause flag run in both modes.

Other `bridge.json` keys added here: `peer_health_urls` (`{"mac": "http://100.x.y.z:8765/health"}`;
http(s) only, host on the vpn `100.64.0.0/10`, a `*.ts.net` name, or loopback; keys are other
servers' ids), `mac_sleep_is_normal` (bool, default false), `search_retention_days` (1 to 3650,
default 90). See `examples/bridge.example.json`.

**Both listeners.** `read_only` is the bridge's one global switch: with the local socket (below)
enabled, the write routes are absent (404) on the Unix socket exactly as on the vpn listener.

## Local socket (14.32)

A second, local-only listener on a Unix socket, for the Mac app to see the Mac's own agents
(the bridge refuses its own vpn node, and a Mac can't reach its own vpn IP). **Off by
default.**

**Config** (`bridge.json`):

```json
"local_socket": {"enabled": false, "path": "~/.agent-console/bridge/bridge.sock"}
```

Absent means off. `path` is required when `enabled` is true: absolute (`~` is expanded), no `..`,
no NUL, at most 103 bytes in UTF-8 (macOS `sun_path` is 104 bytes with the NUL). The Mac path is
`~/.agent-console/bridge/bridge.sock` (about 41 bytes expanded, `/Users/user/...`). `check-config`
and the first line of `serve` say `local socket: <path>` or `local socket: off`.

**Why this path (no app group).** The Mac app is signed "Sign to
Run Locally" with no team, so it has no app-group container. A socket inside the app's own
container would also trigger macOS's prompt about one app reaching another app's data. Instead the
socket sits in a folder of the user's own, and the sandboxed app reaches it through one narrow
entitlement: `com.apple.security.temporary-exception.files.home-relative-path.read-write` on
`/.agent-console/bridge/`.

**A sandboxed client also needs a network-outbound allowance (D4).** Under the macOS sandbox,
connecting to a Unix socket counts as an outbound network connection, so the file exception above
is not enough on its own. Decision 14.36 grants exactly one:
`com.apple.security.temporary-exception.sbpl` with

```
(allow network-outbound (remote unix-socket (path-literal "/Users/user/.agent-console/bridge/bridge.sock")))
```

It covers that single socket file only: no wildcard, no subpath. Any other path or rule needs a
new yes from Owner.

**The folder.** The socket's folder is `~/.agent-console/bridge/`. It must be a real folder owned
by the bridge's uid with mode 0700 (no group or other bits). The bridge creates `bridge/` itself,
0700, when `~/.agent-console` exists and is owned by that uid. If `~/.agent-console` is missing,
`serve` refuses to start with a message saying so; create `~/.agent-console` (0700) first, or
leave `local_socket` off.

**Start-up** (the bridge refuses to start, with a message, if any check fails):
- the socket's folder must be a real folder (not a symlink), owned by the bridge's uid, with no
  group or other permission bits; a missing folder is created 0700 if its own parent is a folder
  of ours;
- at the path: nothing, or a stale socket of ours (removed, and logged). A regular file, a
  symlink, a folder, someone else's socket, or a socket something still listens on is refused;
- after the bind the socket is chmod 0600 and checked; on shutdown it is unlinked only if it is
  still the same inode.

**Who is accepted.** Only the uid running the bridge, read from the kernel for each connection:
Linux `SO_PEERCRED`; macOS `getsockopt(SOL_LOCAL, LOCAL_PEERCRED)` (a `struct xucred`, version 0,
what `getpeereid` uses). Any other platform, or any error, is a refusal (fail closed). No
vpn whois is done on this listener. A refused peer gets `403 {"error":"forbidden"}` and an
audit line with `peer: "local"`, its `uid` and the reason (`local: wrong uid <n>` or
`local: peer credentials unavailable: <why>`); refusals are rate-summarised under the key
`local`, like other refusals.

**Host rule.** Only `Host: localhost`, with no port. The browser guard is the same as on the
vpn listener: any `Origin` or `Sec-Fetch-*` header is refused on every path but `/health`,
reads, writes and the stream included.

**Caller identity.** Every local client is one device: role `device` (an operator, as every
listed device is), `device` `"local"`, `node` `"local:uid:<uid>"`, `user` the bridge's login name
(or `uid:<n>`). `/v1/whoami` answers `{"device": "local", "node": "local:uid:<uid>", ...}`. The
same-node confirm rule, the pending cap, and the 30/min input and 3/min approval limits apply to
it as one device: a pending made over the socket can be confirmed only over the socket, and a
vpn device's pending can't be confirmed over the socket. Audit lines say `peer: "local"` and
carry `uid`.

**Same routes, same tiers.** The same handler and app serve both listeners, including the
WebSocket stream (`/v1/stream`) with the same hub.

**Client side (the Mac app target's).** URLSession can't connect to a Unix socket, but Network.framework
can. The Mac app target builds the transport itself, not the Kit: `NWConnection(to: .unix(path:),
using: .tcp)`, carrying plain HTTP/1.1 with `Host: localhost` and the WebSocket upgrade over the
same connection type.

## 11. Not in v1

Starting one session (only a department's recipe), withdrawing a waiting item, and takeover of a
terminal are not routes. Stopping herdr, reloading its config, plugin install and a general "run
this command" route are never offered.
