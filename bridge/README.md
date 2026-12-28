# console-bridge

The Agent Console bridge: one small service per agent server, in front of herdr.
Python 3 standard library only (no pip needed), tests with `unittest`.

## Layout

```
bridge/
  console_bridge/          the package
    config.py              bridge.json: load + strict validation, vpn-only bind check
    devices.py             devices.json: load/save (atomic, 0600), hot reload, self-node refusal
    whois.py               VPN whois: LocalAPI socket or the VPN app's CLI, 30 s cache, fail closed
    auth.py                decide(): the pure allow/refuse rule
    audit.py               append-only JSON lines, <audit_dir>/YYYY-MM.jsonl, 0600
    server.py              HTTP(S) server, BridgeApp.authorize() gate, router, /health, /v1/whoami
    cli.py, __main__.py    python3 -m console_bridge ...
    herdr_client.py, state.py, model.py, readers/   (B2, B4)
    websocket.py           RFC 6455 server side, stdlib (B3)
    streaming.py           /v1/stream: state stream + shared read-only terminal observers (B3)
    app.py                 Runtime: builds every part from the config, threads, `serve` (AP1, AP2:
                           read-only switch, W2/X1/A1/C3/C4 wiring, peer and search threads)
    api.py                 the /v1 read routes, search and transcripts, and the alert ack (AP1, AP2)
    control.py             /v1/input/text, /v1/input/keys, /v1/approve, /v1/confirm, /v1/pending:
                           server-side tiers, pending/confirm, compare-and-send, limits, audit (C1)
    herdr_input.py         the ONLY herdr client that can send input (3 methods); control.py only (C1)
    lifecycle.py, routes_lifecycle.py   department start/stop recipes, session /exit (C3)
    waiting_answer.py, routes_waiting.py answering waiting items (C4)
    audit_query.py, routes_audit.py      the audit view and export (A1)
    search.py              transcript search index (SQLite FTS5) and transcript open (X1)
    peers.py               peer /health checks and the server_down rule (W2)
    secret_filter.py       the one shared secret-text filter (push text, journal, search, audit view)
    alerts.py, watcher.py, notify.py, journal.py, graph.py, procinfo.py, transcripts.py, spawns.py
                           alert store, watcher rules, push routing, daily journal, graph builder (W1, J1, B2b)
  tests/                   test_<module>.py; fixtures/<area>/ for recorded data
  examples/                bridge.example.json, devices.example.json, departments.example.json,
                           notify.example.json (placeholders only)
API.md                     the API reference: every route, the stream, types, errors
docs/                      the original per-wave route notes (superseded by API.md)
```

## Tests

```
python3 -m unittest discover -s bridge/tests -t bridge      # from the repo root
```

Tests bind only to `127.0.0.1` port 0, use temp folders for every file they write, and use a
fake LocalAPI on a temporary Unix socket. They never touch `~/.config` or `~/.local/state`.

## Config files (JSON; never in the repo)

`~/.config/agent-console/bridge.json` (see `examples/bridge.example.json`):

| key | meaning |
|---|---|
| `server_id` | short name, e.g. `linux` |
| `listen_host`, `listen_port` | this server's **vpn** IP (100.64.0.0/10 or fd7a:115c:a1e0::/48) and port |
| `host_names` | optional list of extra names clients may put in the `Host` header, e.g. `["server1.<vpn>.ts.net"]` (no port, no wildcard). Any other `Host` than these and `listen_host` gets 403 (DNS-rebinding guard). |
| `owner_login` | the owner's vpn login (`UserProfile.LoginName`) |
| `self_node` | this server's StableID (`vpn status --json` → `Self.ID`) |
| `peer_nodes` | other agent servers' StableIDs: `GET /health` only |
| `tls_cert`, `tls_key` | optional, both or neither: serve HTTPS (TLS 1.2+) |
| `devices_path` | default `~/.config/agent-console/devices.json` |
| `audit_dir` | default `~/.local/state/agent-console/audit` |
| `state_dir` | default `~/.local/state/agent-console`: `usage.json`, `jobs/`, `alerts.json`, `journal/`, `usage-pause`, `session-crons.json`, `search/` |
| `agents_root` | default `~/agents`: `<dept>/briefs`, `<dept>/notes`, and `waiting/` |
| `departments_path` | default `~/.config/agent-console/departments.json` (see `examples/departments.example.json`); reloaded on change; missing means no departments and a note in `/v1/state.problems` |
| `notify_path` | default `~/.config/agent-console/notify.json`; missing or invalid means dry-run pushes |
| `herdr_socket`, `herdr_bin` | defaults `~/.config/herdr/herdr.sock`, `~/.local/bin/herdr` |
| `transcripts_root` | default `~/.claude/projects` (graph: finished engineers, sub-agents) |
| `repos` | repository paths used to confirm commit hashes for the Kanban board (read-only `git cat-file`) |
| `read_only` | default **true**: no write route is registered (input, approve, confirm, pending, lifecycle, waiting answer, alert ack: all 404) and no input client is built. Set `false` to enable them. `/v1/state.read_only` shows the mode. |
| `jobs_source` | `"systemd"` (default: the user's `systemctl` timers) or `"launchd"` (the Mac: plists in `launchd_agents_dir`, evidence from read-only `launchctl print gui/<uid>/<label>`). Anything else is a config error. `check-config` prints it. |
| `launchd_agents_dir` | default `~/Library/LaunchAgents` (`~` expanded, must be absolute). Used only when `jobs_source` is `launchd`: top-level `*.plist` files only; symlinks, non-regular, hidden and over-256-KiB files are skipped; at most 200 files; labels must match `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`. Never runs load, unload, bootstrap, bootout, kickstart, enable, disable, start, stop or submit. |
| `launchd_label_prefixes` | default `[]`. A list of label prefixes (e.g. `["com.example."]`) for `jobs_source: "launchd"`: only labels starting with one are listed, so third-party LaunchAgents stay out. A label named in a department's `jobs` (departments.json) is always listed. With `[]`: only department-named labels if any department names a job, otherwise every label. Plists that are filtered out are never passed to `launchctl`; the count appears in the jobs problem note (no names). Also, the bridge keeps its own `<state_dir>/launchd-runs.json` (mode 0600; last `runs` per label and up to 20 observations): a poll that sees `runs` go up counts as evidence of a run at that poll's time, so a calendar job is `ok` (not `missed`) without the `agent-console-job` wrapper; its precision is one poll interval (about 30 s). The first poll infers nothing. |
| `peer_health_urls` | optional `{"mac": "http://100.x.y.z:8765/health"}`: other servers' `/health`, polled every 60 s by its own thread; vpn (`100.64.0.0/10`, `*.ts.net`) or loopback hosts only |
| `mac_sleep_is_normal` | default false; true when the Mac is not expected to be always on: a sleeping Mac is `asleep`, not `server_down`, unless a Mac job is due |
| `search_retention_days` | default 90 (1 to 3650): transcript index retention and how far back a transcript can be opened |
| `whois_backend` | `"localapi"` (default) or `"vpn_cli"` (the Mac's VPN GUI app, decision 14.33). Anything else is a config error. |
| `whois_socket` | absolute path, default `/run/tailscale/tailscaled.sock`: the LocalAPI socket (`localapi`) |
| `vpn_cli` | absolute path, default `/Applications/Tailscale.app/Contents/MacOS/Tailscale` (`vpn_cli`); form only, the file need not exist for `check-config` |
| `local_socket` | optional `{"enabled": false, "path": "<absolute path>"}` (LS1, decision 14.32). Absent or `enabled: false` means off (the default). `path` is required when enabled: absolute (`~` expanded), no `..`, no NUL, at most 103 bytes in UTF-8. The Mac path is `~/.agent-console/bridge/bridge.sock` (no app group; the Mac app is not team-signed). |

Unknown keys are refused. There is no config key or CLI flag for loopback or any other bind:
loopback exists only as the in-code `allow_loopback_for_tests=True` used by the tests.

`~/.config/agent-console/devices.json` (see `examples/devices.example.json`):
`{"devices": [{"name": "iPhone", "node": "<StableID>"}]}`. Reloaded on change, no restart.

## Commands

Run from `bridge/` (or with `PYTHONPATH=bridge`):

```
python3 -m console_bridge check-config            # validate, print the bind address; binds nothing
python3 -m console_bridge check-config --probe-whois   # also one whois of listen_host (ok/FAILED; non-zero on failure)
python3 -m console_bridge serve                   # assemble everything and run on listen_host:listen_port
python3 -m console_bridge devices list
python3 -m console_bridge devices add "iPhone" <StableID or vpn IP>
python3 -m console_bridge devices remove "iPhone"
```

`serve` starts the herdr feed thread, the watcher (every 15 s; pushes are dry-run unless `notify.json`
says `ssh`; it also writes and clears the usage pause flag), the journal scheduler (23:55 local), the
search index thread (every 45 s), the peer check thread (every 60 s, only with `peer_health_urls`) and
the stream hub, and stops all of them, plus every observer process, on SIGTERM or SIGINT. Its first
line says `read-only` or `read-write`, and ends `local socket: <path>` or `local socket: off`
(`check-config` prints the same `local socket:` line).

**Local socket (LS1, decision 14.32).** The Mac app can't reach the Mac's own bridge over the
vpn (the bridge refuses its own node, and a node can't reach its own vpn IP), so with
`local_socket.enabled` the bridge also listens on a Unix socket at `local_socket.path`. Same
handler, routes, tiers and `read_only` switch as the vpn listener; no whois. It accepts only
the uid running the bridge (Linux `SO_PEERCRED`, macOS `LOCAL_PEERCRED`; any other platform or
error is a refusal), only `Host: localhost`, and treats every local client as one device,
`local`. `serve` refuses to start if the socket's folder is not a real folder of ours with no
group/other permission bits (it creates a missing folder 0700 when its own parent is ours), or if
anything but a stale socket of ours is at the path; the socket is made 0600 and removed on
shutdown. The Mac path is `~/.agent-console/bridge/bridge.sock`; its folder `bridge/` is 0700 and is created only if `~/.agent-console` exists and is ours. See `API.md`, "Local socket (14.32)".

`--config PATH` works before the subcommand, for every command, and (since WB1) also after it:
after `serve`, `check-config`, `devices list`, `devices add NAME NODE_OR_IP` and
`devices remove NAME`. Only `devices --config PATH add ...` (between `devices` and its subcommand)
is not accepted. Both of these work:

```
python3 -m console_bridge --config ~/.config/agent-console/bridge.json devices add "iPhone" 100.x.y.z
python3 -m console_bridge devices add "iPhone" 100.x.y.z --config ~/.config/agent-console/bridge.json
```

Without it the config is `~/.config/agent-console/bridge.json`. `devices add` with an IP resolves it with whois and refuses
this server's own node, peer servers, tagged nodes and other users' nodes.

## Security model in five lines

1. Binds only to the server's vpn IP; `0.0.0.0`, `::`, LAN, public and names are refused. (The optional local Unix socket, off by default, is the only other listener; it accepts only the bridge's own uid.)
2. Every request (and, from B3, every WebSocket upgrade) goes through `BridgeApp.authorize()`: whois of the peer, fail closed. `whois_backend` picks how: `"localapi"` (default; tailscaled's socket, `whois_socket`) or `"vpn_cli"` (the Mac's VPN app tool, `vpn_cli`, run as `whois --json <ip:port>` only, with an environment of exactly `PATH=/usr/bin:/bin`, `HOME` and `TAILSCALE_BE_CLI=1`, which the GUI binary needs to act as its CLI (WB2); decision 14.33). `check-config` prints which one is in use; `check-config --probe-whois` runs one lookup of `listen_host` and prints only `ok (<node name>)` or `FAILED: <short reason>`.
3. Allowed only if the user is `owner_login`, the node is in the device list and has no tags; never the server's own node; peers get `GET /health` only.
4. Every refusal is `403 {"error":"forbidden"}`; the reason goes only to the audit log (one 0600 JSON line per request).
5. If the audit line cannot be written, everything except `/health` is refused (503).

## Adding routes (later steps)

```python
from console_bridge.server import BridgeApp

def snapshot(ctx):                 # ctx: RequestContext
    # ctx.caller.device_name, ctx.caller.node, ctx.query, ctx.body (parsed JSON), ctx.app
    return 200, {"workspaces": []}

app.router.add("GET", "/v1/snapshot", snapshot)
```

Paths may have `<name>` segments (`/v1/journal/<date>`); the decoded value arrives in `ctx.params["name"]`.
The `/v1` routes live in `api.py`; the data behind them comes from `app.Runtime`. Reference: `API.md`.

- Handlers return `(status, dict)`. Responses are JSON with `Cache-Control: no-store`.
- Auth runs before routing; handlers only ever see an allowed caller. Peers never reach a handler other than `/health`.
- Request bodies: JSON, at most 64 KiB, `Content-Length` required (no chunked).
- The per-request audit line is written after the handler. A handler with side effects (C1 control) must call `ctx.app.audit.append({...})` itself **before** acting and refuse if it raises. Extra keys in audit records are fine.
- WebSocket (B3): call `app.authorize(handler)` before switching protocols; refuse with 403 when `outcome.allowed` is false.

## Control (C1)

The routes and their answers are in `API.md` section 5 (and lifecycle, C3, in section 9; the
waiting answer, C4, in section 8). They exist only when `read_only` is false. The rules that keep
them safe:

- **One door.** `herdr_input.HerdrInputClient` is the only code that can send input to herdr, and it
  knows three methods (`pane.send_text`, `pane.send_keys` with an allow-list of keys,
  `agent.prompt`), always with an explicit pane id. It is built only by `control.Controller`
  (a constructor key; a test fails if any other module names it). B2's read client still refuses
  every write method.
- **Tiers come from the pane, not the request**: 1 = text to an idle agent; 2 = keys or an approval
  on an agent; 3 = anything into a plain shell pane; 3T = anything in a sensitive department. Panes
  in no department are refused.
- **Two-step** for 2/3/3T: in-memory pendings, 60 s, same vpn node, once, hash, typed name;
  3T waits 5 s and sends a push after the send.
- **Compare-and-send**: the pane is read again right before sending (Tier 1 too).
- **Audit before acting**; if the line can't be written nothing is sent. Secret-looking text is
  refused. 30 inputs and 3 approvals per minute per device.
- `Controller.request(..., tier1_only=True)` refuses (`not_tier1`, no pending) above Tier 1; the
  waiting answer's "tell the session" uses it.
- Every control, lifecycle and waiting audit line carries `department_id` (A1's filter).
- Tests use only `tests/test_herdr_input.InputFakeHerdr` (B2's fake plus the three input methods).
  Never point a test or a script at the real herdr socket.

## Stream protocol (B3, `GET /v1/stream`, version 1)

`websocket.py` is a standard-library RFC 6455 server; `streaming.py` holds the protocol.
Enable it with:

```python
from console_bridge import streaming
mgr = streaming.ObserverManager([herdr_path], store, herdr_client)
streaming.install(app, streaming.StreamHub(app, store, mgr))
# on exit: hub.shutdown()   (closes sockets with 1001, stops every observer)
```

**Gate.** The upgrade goes through the same `authorize()` decision as every request, and the
upgrade gets an audit line (`event: stream.upgrade`, status 101). Devices only: peers get 403.
A request with an `Origin` header (a browser) gets 403, so a web page on a listed device can't
read terminals. The device is re-checked every 60 s and the socket is closed (1008) if it was
removed. Opens, refused ops (the first 5) and the close are audited too.

**Server messages** are JSON text, each with `"v":1` and a `"type"`:

| type | fields |
|---|---|
| `snapshot` | `counter`, `ts`, `server`, `workspaces`, `sessions` (Session dicts with derived state). On connect and on `resnapshot`. |
| `changes` | `counter`, `ts`, `sessions` (changed only), `removed` (terminal ids), optional `server`, `workspaces` |
| `heartbeat` | `counter`, `ts`; after 15 s without any other message |
| `pong` | `id` (echoed) |
| `stream_opened` | `terminal_id`, `cols`, `rows`, `mode` |
| `frame` | `terminal_id`, `seq`, `full`, `cols`, `rows`, `mode`, `encoding` (`ansi`), `bytes` (base64 VT) |
| `resync` | `terminal_id`: frames were dropped for this socket; wait for the next full frame |
| `stream_mode` | `terminal_id`, `mode`, `reason` |
| `stream_closed` | `terminal_id`, `reason` (`closed by client`, `terminal closed`, `terminal gone`) |
| `error` | `code`, `message`, optional `op`, `terminal_id` |

`mode` is `observe` (`herdr terminal session observe`, deltas) or `fallback` (`pane.read
visible ansi` once a second, every frame full). `seq` is the bridge's per-terminal number and
keeps counting across observer restarts. Client rule: apply a `full` frame, then deltas in
`seq` order; on a gap or a `resync`, drop the screen until the next `full` frame.

**Client ops** (JSON text): `{"op":"open","terminal_id","cols","rows"}`,
`{"op":"close","terminal_id"}`, `{"op":"ping","id"}`, `{"op":"resnapshot"}`. Nothing else:
any other op (there is no input of any kind) is an `error` (`unknown_op`) and is audited;
20 refused ops close the socket. Error codes: `bad_op`, `unknown_op`, `bad_request`,
`unknown_terminal`, `terminal_gone`, `not_open`, `too_many_streams`, `server_busy`,
`unavailable`.

**Limits.** cols 20 to 500, rows 5 to 200 (clamped). 4 open terminals per socket, 12
observers in total; one observer per (terminal, size), shared by every socket watching it,
stopped when the last one leaves. Client messages at most 64 KiB. Ping every 20 s; a peer
silent for 60 s is dropped. Backpressure: frames for a socket with more than 256 KiB queued
are dropped and the socket gets one `resync`; anything past 4 MiB queued closes it (1008).

**Observer health.** An observer that exits, prints garbage, never sends its first frame, or
stays silent for 30 s while the pane's `revision` moved is restarted (backoff 1, 2, 4 s).
After 3 failures in 5 minutes that terminal switches to the fallback until it is closed. An
idle pane's silence is normal and is not a stall.
