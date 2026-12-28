# Audit routes (A1)

> **Superseded (AP2, 2026-12-18):** these routes are wired in `app.py` and documented in
> `bridge/API.md` (the reference). This file is kept as the original wave note.

Registered by `routes_audit.register_routes(router, runtime)`. Devices only; a peer server or
unlisted node gets `403 {"error":"forbidden"}` from the gate. Read-only over
`<audit_dir>/YYYY-MM.jsonl`. Every text field in a row passes the shared secret filter again
(a secret-looking word becomes `[hidden]`).

## `GET /v1/audit`

Newest first, one page per call.

Query (all optional; repeat a name for "any of"):
`device`, `server`, `department`, `session` (= `terminal_id`), `action`, `tier`, `result`
(exact match), `since`, `until` (`YYYY-MM-DD` or ISO 8601; a date-only `until` covers that whole
day; naive times are UTC), `limit` (default 100, capped at 500), `cursor` (from `next_cursor`).

`department` matches `department_id` (or `department`); `server` matches `server` (or `server_id`).
Only the month files the date range can touch are read.

200: `{"rows": [<audit record>...], "count": n, "next_cursor": "2026-12:4096" | null,
"malformed_skipped": n, "limit": n, "max_page": 500, "filter": {...}, "server_id": "linux"}`.
Paging is stable while lines are appended (the cursor is a file position; new lines sit after it).
`malformed_skipped` counts unreadable lines met while scanning this page.
400: `{"error":"bad request","field":"since|until|cursor|limit"}`.

## `GET /v1/audit/export?format=csv|json&<same filters>`

Up to 10 000 rows, newest first. Before any data is returned an `audit_export` line is written
(`device`, `node`, `user`, `server`, `format`, `filter`, `row_count`, `truncated`). If that write
fails the answer is `503 {"error":"unavailable"}` and no data is returned. A bad or missing
`format` is `400` with `field: "format"` and writes nothing.

200 (json): `{"format":"json","row_count":n,"truncated":bool,"max_rows":10000,
"malformed_skipped":n,"filter":{...},"server_id":"linux","rows":[...]}`.
200 (csv): same keys, but instead of `rows` there is `"content"` (the CSV text, CRLF line ends,
header row first) and `"filename"`. Handlers can only return JSON objects, so the app saves
`content` to a file. Columns: ts, event, device, server, department, terminal_id, action, tier,
result, code, text, keys, option, prompt_text, pending_id, method, path, status, reason.
Any cell starting with `=`, `+`, `-`, `@`, tab or CR gets a leading `'` (spreadsheet formula
injection). `truncated: true` means more rows matched than were exported; narrow the filter.
