import importlib.util
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDER = os.path.join(HERE, "usage-recorder.py")

SAMPLE = {
    "session_id": "abc-123",
    "rate_limits": {
        "five_hour": {"used_percentage": 42.5, "resets_at": 1800000000},
        "seven_day": {"used_percentage": 17, "resets_at": 1800500000},
    },
    "context_window": {"used_percentage": 10},
}


def run(stdin, state_dir):
    env = dict(os.environ, AGENT_CONSOLE_STATE_DIR=str(state_dir))
    return subprocess.run([sys.executable, RECORDER], input=stdin, capture_output=True, env=env)


def test_writes_reading(tmp_path):
    r = run(json.dumps(SAMPLE).encode(), tmp_path)
    assert r.returncode == 0
    got = json.loads((tmp_path / "usage.json").read_text())
    assert got["five_hour_pct"] == 42.5
    assert got["weekly_pct"] == 17
    assert got["five_hour_resets_at"] == 1800000000
    assert got["weekly_resets_at"] == 1800500000
    assert got["session_id"] == "abc-123"
    assert got["source"] == "claude-code-statusline"
    assert abs(got["time"] - time.time()) < 30


def test_no_stdout(tmp_path):
    r = run(json.dumps(SAMPLE).encode(), tmp_path)
    assert r.stdout == b""
    r = run(b"garbage", tmp_path)
    assert r.stdout == b""


def test_bad_input_exits_zero_and_logs(tmp_path):
    r = run(b"not json {", tmp_path)
    assert r.returncode == 0
    assert (tmp_path / "usage-errors.log").exists()
    assert not (tmp_path / "usage.json").exists()


def test_empty_input_exits_zero(tmp_path):
    r = run(b"", tmp_path)
    assert r.returncode == 0
    assert r.stdout == b""


def test_no_rate_limits_writes_nothing(tmp_path):
    r = run(b'{"session_id": "x"}', tmp_path)
    assert r.returncode == 0
    assert not (tmp_path / "usage.json").exists()


def test_unwritable_state_dir(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    r = run(json.dumps(SAMPLE).encode(), blocker / "sub")  # parent is a file
    assert r.returncode == 0
    assert r.stdout == b""


def test_under_100ms(tmp_path):
    # the script's own work, measured in-process (interpreter start-up excluded)
    spec = importlib.util.spec_from_file_location("usage_recorder", RECORDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.environ["AGENT_CONSOLE_STATE_DIR"] = str(tmp_path)
    try:
        t = time.perf_counter()
        mod.record_usage(json.dumps(SAMPLE).encode())
        in_process = time.perf_counter() - t
    finally:
        del os.environ["AGENT_CONSOLE_STATE_DIR"]
    assert in_process < 0.1
    # and the whole process, start to finish
    best = min(_timed(tmp_path) for _ in range(5))
    assert best < 0.1, best


def _timed(state_dir):
    t = time.perf_counter()
    run(json.dumps(SAMPLE).encode(), state_dir)
    return time.perf_counter() - t

