# Lifecycle routes (C3): start and stop departments, stop one session

> **Superseded (AP2, 2026-12-18):** these routes are wired in `app.py` and documented in
> `bridge/API.md` (the reference). This file is kept as the original wave note.

Code: `console_bridge/lifecycle.py` (design note in its docstring), `console_bridge/routes_lifecycle.py`,
the pending/confirm hooks in `control.py`. Plan: sections 3 (Department recipe), 6 (usage pause),
8 (tiers, never list), decisions 14.4 and 14.9.

**Wiring.** `routes_lifecycle.register_routes(runtime.app.router, runtime)` after `control.install`.
`app.py` does not call it yet (the PM's step). When it is wired, `test_control_routes.test_no_other_write_routes`
must list the three new POST routes.

## Routes

All three: devices only (peers and everyone else get 403 from the gate); a request with an `Origin`
header gets 403 and an audit line (`code: browser_origin`); `Content-Type: application/json`
required (415); body capped at 1 KiB (413); the body must be exactly `{}` (any key → 400). The
request names only the department or terminal and the verb.

| Route | Action | Tier |
|---|---|---|
| `POST /v1/departments/<id>/start` | runs the department's `start` recipe | 3 (3T for a sensitive department) |
| `POST /v1/departments/<id>/stop` | runs the department's `stop` recipe | 3 (3T) |
| `POST /v1/sessions/<terminal_id>/stop` | sends the fixed prompt `/exit` to that agent pane | 2 (3T if the pane is placed in a sensitive department by label, cwd or foreground cwd) |

There is no route to start one session (see the design note): a department's `start` recipe does it.

**Answer: `202 {"pending": {...}}`**, the same pending object as C1 (`id`, `hash`, `tier`, `action`,
`server_id`, `terminal_id` (`""` for departments), `created_at`, `expires_at`,
`typed_name_required`, `confirm_not_before`, `department_id`, `workspace_label`), plus `argv`
(departments: the exact argv that will run, `~` expanded) or `text` (`"/exit"`). It is listed in
`GET /v1/pending`.

**Confirm** with C1's `POST /v1/confirm {"id", "hash", "typed_name"}`: same vpn node, within
60 s, once (any attempt from that node uses it up), matching hash (SHA-256 of action, server,
terminal id and `{"department", "argv"|"text"}`), Tier 3/3T: the department's **name** typed
(case and outer spaces ignored), 3T: not before 5 s. Then every guard is checked again.

Confirm answers:
- department, recipe exit 0: `200 {"done": true, "action", "department_id", "tier", "pending_id",
  "result": "done", "exit_code": 0, "output_first_line"}`
- exit code not 0 or could not start: `502 {"error": "refused", "code": "recipe_failed", ...same fields}`
- timeout: `504 {"code": "recipe_timeout", ...}` (the recipe's process group is killed)
- session stop: `200 {"sent": true, "action": "session_stop", "terminal_id", "tier", "pending_id", "note"}`;
  `/exit` is admitted to herdr's queue: watch the pane close.

## Refusals (`{"error": "refused", "code", "message"}`)

| Status | Code | When |
|---|---|---|
| 400 | `bad_request` | department id not `[a-z0-9-]`, bad terminal id, unknown verb |
| 404 | `unknown_department`, `unknown_pane` | |
| 409 | `wrong_server` | the department's `server_id` is not this server |
| 409 | `no_recipe` | the department has no recipe for that action |
| 409 | `recipe_not_argv` | the recipe is a string (it would need a shell); use an argv list |
| 409 | `recipe_refused` | the recipe calls herdr's never list (server commands, plugins, integrations, takeover, scrollback, reload config) |
| 409 | `no_folder` | `<agents_root>/<basename(folder)>` is not a folder here |
| 409 | `paused` | start only: the usage pause flag exists (stop is still allowed) |
| 409 | `duplicate` | start only: the department has a live agent session (`live_terminal_ids`), and the recipe has no `allow_multiple` |
| 409 | `not_agent`, `agent_busy`, `agent_blocked` | session stop: only an idle/done agent pane (Esc it first, Tier 2 via C1) |
| 409 | `state_changed`, `pane_gone`, `busy` | at confirm: the recipe or pane changed; a run of this department is in progress |
| 409/410/404 | C1's confirm codes | `hash_mismatch`, `too_early`, `typed_name_wrong`, `expired`, `no_such_pending` |
| 429 | `rate_limited`, `too_many_pending` | 6 lifecycle requests a minute per device; 10 open pendings per device (shared with C1) |
| 502 | `herdr_unavailable` | herdr could not be read |
| 503 | `{"error": "unavailable"}` | the audit line could not be written: nothing runs |

## Recipes (`~/.config/agent-console/departments.json`, never in the repo)

```json
"start": ["herdr", "agent", "start", "eng", "--kind", "claude", "--pane", "w1:p1"],
"stop":  {"argv": ["~/agents/workshop/stop.sh"], "timeout_s": 30},
"start": {"argv": ["./start.sh"], "allow_multiple": true}
```

- An argv list, or an object `{"argv": [...], "allow_multiple": false, "timeout_s": 60}`
  (`timeout_s` 1 to 300, default 60). A plain string is stored but never run.
- Runs with `shell=False`, `cwd` = `<agents_root>/<basename(folder)>`, stdin closed, its own
  process group, environment only `PATH` (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`,
  `/usr/bin`, `/bin`), `HOME`, `LANG=C.UTF-8`, `USER`, `LOGNAME`. Only a leading `~` in an argv
  element is expanded. Output (stdout+stderr, first 64 KiB) is captured; its first non-empty line,
  secret-cut, goes into the audit line and the answer.
- One run per department at a time. The run happens outside the control lock.

## Audit lines (`event: "lifecycle"`)

`action`: `department_start`, `department_stop`, `session_stop`, `sensitive_push`. `result`:
`received`, `refused` (with `code`), `pending` (with `pending_id`, `tier`, `argv` or `text`, `cwd`),
`running` / `sending` (**written before acting**; if it fails nothing runs), then `done`, `failed`,
`timeout` (with `exit_code`, `output_first_line`, `error`) or `sent`. Confirm attempts and
expiries are C1's `event: "control"` lines (`action: confirm` / `expire`). For a 3T action a push
("Sensitive lifecycle action") goes through the notifier after the run, done or failed.
