#!/usr/bin/env python3
"""Usage recorder for Agent Console, run as (or chained from) the Claude Code status-line command.

It reads the status-line JSON from stdin, writes the usage reading atomically to
~/.local/state/agent-console/usage.json, and prints NOTHING to stdout (so it
adds nothing to the status line when chained after another command). It always exits 0; any
failure is logged to usage-errors.log in the state folder.

Standard library only, no network. Env override (tests): AGENT_CONSOLE_STATE_DIR.
"""
import json
import os
import sys
import tempfile
import time

DEFAULT_STATE_DIR = "~/.local/state/agent-console"


def state_dir():
    return os.path.expanduser(os.environ.get("AGENT_CONSOLE_STATE_DIR", DEFAULT_STATE_DIR))


def build_reading(data, now=None):
    """Return the reading dict, or None when rate_limits is absent."""
    now = time.time() if now is None else now
    rl = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(rl, dict):
        return None
    five = rl.get("five_hour") or {}
    week = rl.get("seven_day") or {}
    five_pct = five.get("used_percentage")
    week_pct = week.get("used_percentage")
    if five_pct is None and week_pct is None:
        return None
    reading = {
        "time": int(now),
        "five_hour_pct": five_pct,
        "weekly_pct": week_pct,
        "five_hour_resets_at": five.get("resets_at"),
        "weekly_resets_at": week.get("resets_at"),
        "source": "claude-code-statusline",
    }
    if data.get("session_id"):
        reading["session_id"] = data["session_id"]
    return reading


def write_atomic(path, reading):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".usage-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(reading, f)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log_error(msg):
    try:
        d = state_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "usage-errors.log"), "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), str(msg).replace("\n", " ")[:300]))
    except Exception:
        pass


def record_usage(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
        reading = build_reading(data)
        if reading:
            write_atomic(os.path.join(state_dir(), "usage.json"), reading)
    except Exception as e:  # never break the status line
        log_error("usage: %s: %s" % (type(e).__name__, e))


def main():
    try:
        raw = sys.stdin.buffer.read()
    except Exception as e:
        log_error("stdin: %s: %s" % (type(e).__name__, e))
        return 0
    record_usage(raw)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException as e:
        log_error("fatal: %s: %s" % (type(e).__name__, e))
        code = 0
    sys.exit(code)
