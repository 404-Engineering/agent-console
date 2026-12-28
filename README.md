# Agent Console

A console for watching and steering a small team of Claude Code agents that run in herdr
sessions on one or more of your own machines. It has two parts:

- **`bridge/`**: a small Python service (standard library only) that runs on each agent server,
  next to herdr. It serves a read-mostly JSON and WebSocket API: sessions and their state, live
  read-only terminals, scheduled jobs and whether they fired, a "waiting on you" queue, usage, a
  graph of who started whom, a Kanban view of briefs and reports, a daily journal, transcript
  search, an audit log and alerts. Write routes (typing, approving permission prompts, starting
  and stopping departments) exist only when you turn them on. Before anything is sent they go
  through tiers, two-step confirms and an audit line.
- **`app/`**: a native macOS SwiftUI client (`AgentConsoleMac`) and a shared Swift package
  (`AgentConsoleKit`) with the wire models and clients.

The bridge is meant to be reachable **only over a private mesh VPN**: it refuses to bind to any
other address, and it identifies every caller with the VPN's own whois before answering. Do not
expose it to the internet.

## Status

Personal project, published as is. The bridge has a large `unittest` suite and has run day to day
on Linux (systemd user service) and macOS (LaunchAgent). The Mac app works against it. iPad and
iPhone clients are not built. Expect rough edges, and read the code before you turn on write routes.

## Concepts

- **Server**: a machine running herdr and one bridge (for example `mac` and `linux`).
- **Department**: a named group of agent workspaces with a folder under `agents_root`
  (see `bridge/examples/departments.example.json`). A department can be marked
  `"sensitive": true`: every action in it needs the strongest confirmation and sends a push
  afterwards.
- **Coordinator**: an optional front-desk agent that routes work to departments; the graph shows
  it at the centre.
- **Briefs and reports**: the Kanban and journal views read `agents/<dept>/briefs/*.md` and
  `agents/<dept>/notes/*-report.md` / `*-progress.md`, a convention for agents that hand work to
  each other through files.

## Run the tests

```
python3 -m unittest discover -s bridge/tests -t bridge            # bridge (Python 3.11+)
swift test --package-path app/AgentConsoleKit                     # Swift package
uv run --no-project --with pytest python -m pytest -q tools/statusline
```

The Mac app's tests run from Xcode (`app/AgentConsoleMac/AgentConsoleMac.xcodeproj`). A few bridge
tests assume Linux and UTC (peer credentials, `ps` start times) and fail elsewhere.

## Configure and run the bridge

1. Copy the examples in `bridge/examples/` to `~/.config/agent-console/` (`bridge.json`,
   `devices.json`, `departments.json`, `notify.json`, without `.example`) and fill in your own
   values: the server's VPN address, your VPN login, node IDs, and the devices allowed to connect.
   Never commit these files.
2. Check it: `PYTHONPATH=bridge python3 -m console_bridge check-config --config ~/.config/agent-console/bridge.json`
3. Run it: `PYTHONPATH=bridge python3 -m console_bridge serve --config ~/.config/agent-console/bridge.json`

On Linux, `deploy/install-linux.sh` installs a hardened systemd user unit (it starts nothing;
`deploy/uninstall-linux.sh` undoes it). On macOS, `deploy/macos/local.agentconsole.bridge.plist` is
a LaunchAgent template. `bridge/README.md` describes every option, and `bridge/API.md` describes
the API.

The Mac app reads its server list from `servers.json` in its Application Support folder. Before
building, replace the placeholders in `app/AgentConsoleMac/Config/`: your user name in the
entitlements, and your VPN DNS suffix in the Info.plist.

## Safety

- `read_only` is **true** by default: no write route exists until you set it to false.
- Only the configured owner login, on a listed device with no tags, gets an answer. Everything
  else gets a bare 403, and the reason goes to the audit log. If the audit log cannot be written,
  the bridge refuses everything except `/health`.
- Text that looks like a secret is never sent, indexed, journaled or pushed.
- No secrets belong in this repository: no keys, tokens, passwords, node IDs or push topics.

## License

MIT, see [LICENSE](LICENSE).
