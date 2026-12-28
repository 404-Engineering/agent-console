# Waiting items: the answer route (C4)

> **Superseded (AP2, 2026-12-18):** these routes are wired in `app.py` and documented in
> `bridge/API.md` (the reference). This file is kept as the original wave note.

Plan: section 3 (WaitingItem), section 8 (Tier 1), decision 14.3. Code:
`console_bridge/waiting_answer.py` (the logic) and `console_bridge/routes_waiting.py` (the route).

## Wiring

`routes_waiting.register_routes(router, runtime)` adds the route. It needs `runtime.waiting_dir`,
`runtime.app.audit`, `runtime.config.server_id`, `runtime.clock`, `runtime.tz` and (for "tell the
session") `runtime.controller` (C1). Call it after the controller exists, e.g. in `Runtime.__init__`
right after `control.install(...)`:

```python
from . import routes_waiting
routes_waiting.register_routes(self.app.router, self)
```

(As of C4 this line is **not** in `app.py`; C4 may not edit it. The PM adds it.)

## `POST /v1/waiting/<id>/answer`

Tier 1: no pending step. Devices only. Refused with 403 if the request has an `Origin` header (a
browser; logged), 415 unless `Content-Type: application/json`, 413 over 16 KiB, 400 for unknown keys.

Request:

```json
{"answer": "A", "tell_session": false, "expected_status": "open"}
```

- `answer` (required): one line, at most 1000 characters, no control characters, no `#` at the start
  or after a space (the waiting reader would cut it as a comment). Leading and trailing spaces are
  dropped. Secret-looking text is refused (422 `secret_text`). If the item has `options`, the answer
  must be one of them (an exact match, else a unique case-insensitive one, stored in the option's
  own spelling), unless the item's front matter has `free_text: true` (default false).
- `tell_session` (optional, default false): also send a short prompt to the asking session.
- `expected_status` (optional, default and only accepted value `"open"`): compare-and-set.

`<id>` is the item's `id` (as `GET /v1/waiting` shows it). It must match
`[A-Za-z0-9][A-Za-z0-9._-]{0,127}` with no `..`. It is matched only against names listed in the
waiting folder: the file whose front matter `id:` equals it, else the file named `<id>.md`.
Symlinks, directories and anything resolving outside the folder are refused.

Response 200:

```json
{"answered": true,
 "item": {"id": "...", "status": "answered", "kind": "decision", "from": "workshop",
          "session": "linux/term_...", "created": 1797438300.0, "options": ["A", "B"],
          "free_text": false, "answer": "A", "answered_at": "2026-12-18T10:00:00-05:00",
          "answered_by": "iPhone"},
 "tell": null}
```

With `tell_session: true`, `tell` is
`{"requested": true, "sent": true|false, "code": null|"...", "message": "...", "terminal_id": "...", "session": "..."}`.
**The answer is saved whether or not the prompt is sent.** `code` when not sent:

| code | meaning |
|---|---|
| `no_session` | the item names no session |
| `other_server` | the session is `<other server>/term_...` |
| `bad_session` | the session value is not a terminal id |
| `unknown_pane` | no such pane on this server |
| `shell_pane` | a plain shell pane: Tier 3, not through this route |
| `sensitive_pane` | a pane in a sensitive workspace: Tier 3T, not through this route |
| `agent_busy`, `agent_blocked`, `unknown_department` | C1's tier decision refused it |
| `needs_confirmation` | the pane changed between this route's check and C1's read, so C1 made a pending action instead of sending; nothing was sent, the pending expires in 60 s |
| `rate_limited`, `state_changed`, `herdr_refused`, `herdr_unavailable`, ... | C1's own refusal |

The prompt is exactly `Owner answered <id>: <answer>`, sent with C1's `Controller.request(caller,
"text", ...)`: compare-and-send, C1's rate limits and its own audit lines.

Errors: `{"error": "refused", "code": ..., "message": ...}` with

| status | code |
|---|---|
| 400 | `bad_id`, `bad_request` (+`field`), `bad_answer` (+`field`) |
| 404 | `not_found` |
| 409 | `not_open` (+`status`), `changed` (edited while being answered), `symlink`, `not_regular_file`, `outside_folder`, `duplicate_id`, `malformed`, `too_large` |
| 422 | `not_an_option` (+`options`), `secret_text` |
| 429 | `rate_limited` (30 answers a minute per device, counted after the shape checks) |
| 503 | `{"error": "unavailable"}`: the audit line could not be written; nothing was written |

## What the write changes

Only four front-matter lines: `status: answered`, `answer`, `answered_at` (ISO 8601 with offset,
in the runtime's time zone), `answered_by` (the device name from the device list). An inline
`# comment` on those lines is kept; a missing key is added just before the closing `---` with the
file's own newline. Every other byte (other keys, comments, the body, CRLF line endings) is
unchanged. The new text is re-parsed and checked before it replaces the file; the replace is a temp
file in the same folder with the same mode, fsynced, then `os.replace`. Right before the replace the
file is read again: if its bytes changed, nothing is written (409 `changed`).

## Audit lines

`event: "waiting"`, `action: "waiting_answer"`, with `device`, `node`, `user`, `server`, `item`,
`file`, `answer` (secret-cut). Results in order: `received`, then `refused` (with `code`) or
`answering` (written **before** the file is touched; if it fails, 503 and no write), then
`answered` or `failed`. A prompt not sent writes `action: "waiting_tell", result: "not_sent"`
with its `code`; a prompt sent shows up as C1's `control` lines.

## Not built

- **`POST /v1/waiting/<id>/withdraw`.** The plan lists `withdrawn` as a status but does not say who
  may withdraw an item from the app (the app's caller is a device, not the asking department).
  Withdrawing stays with the department, which edits its own file.
