# Status-line usage recorder

Usage source for Agent Console: the Claude Code status-line JSON (`rate_limits`), recorded to
`~/.local/state/agent-console/usage.json`. The bridge's usage reader picks it up from there.

`usage-recorder.py` reads the status-line JSON on stdin, writes `usage.json` atomically, and prints
**nothing** to stdout. It always exits 0, logs failures to `usage-errors.log` in the state folder,
uses only the standard library, makes no network calls, and takes a few tens of milliseconds.

## Install

Point Claude Code's `statusLine.command` at it in `~/.claude/settings.json`:

    {"statusLine": {"type": "command", "command": "python3 <path>/tools/statusline/usage-recorder.py"}}

If you already have a status-line command, run the recorder after it with the same stdin
instead (it prints nothing, so it does not change what your status line shows). Try it first with
a throwaway settings file (`claude --settings <file>`) before changing your real settings.

## Tests

    uv run --no-project --with pytest python -m pytest -q tools/statusline
