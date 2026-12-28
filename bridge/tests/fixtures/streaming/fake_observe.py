"""Fake `herdr terminal session observe` for tests. Never talks to herdr.

Usage (as the bridge runs it): fake_observe.py terminal session observe <target> --cols C --rows R

Behaviour comes from $FAKE_OBSERVE_DIR/<target>.json, else $FAKE_OBSERVE_DIR/default.json,
else {"mode": "frames"}. Read at every start, so a test can change it between restarts.
Each start appends "<target> <cols> <rows> <pid>" to $FAKE_OBSERVE_DIR/starts.log.

Modes:
  frames      print frames.ndjson (full frame first), then a delta every `interval` s forever
              (or `count` deltas, then stay silent)
  silent      print nothing, stay alive
  stall_after print `n` frames, then stay silent
  die         exit 1 at once
  die_after   print `n` frames, then exit 1
  closed      print one frame, then a terminal.closed record, then exit 0
  garbage     print a non-JSON line
"""
import base64
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    args = sys.argv[1:]
    if args[:3] != ["terminal", "session", "observe"]:
        sys.exit(2)
    target = args[3]
    cols = int(args[args.index("--cols") + 1])
    rows = int(args[args.index("--rows") + 1])
    ctl = os.environ.get("FAKE_OBSERVE_DIR", "")
    cfg = {"mode": "frames"}
    for name in (target + ".json", "default.json"):
        p = os.path.join(ctl, name)
        if ctl and os.path.exists(p):
            with open(p) as f:
                cfg = json.load(f)
            break
    if ctl:
        with open(os.path.join(ctl, "starts.log"), "a") as f:
            f.write("%s %d %d %d\n" % (target, cols, rows, os.getpid()))

    with open(os.path.join(HERE, "frames.ndjson")) as f:
        recorded = [json.loads(line) for line in f if line.strip()]

    seq = [0]

    def emit(rec):
        seq[0] += 1
        rec = dict(rec, seq=seq[0], width=cols, height=rows)
        sys.stdout.write(json.dumps(rec) + "\n")
        sys.stdout.flush()

    def delta(i):
        raw = ("\x1b[?2026h\x1b[3;1Hdelta %d\x1b[?2026l" % i).encode()
        return {"type": "terminal.frame", "full": False, "encoding": "ansi",
                "bytes": base64.b64encode(raw).decode()}

    def frames(n):
        for i in range(n):
            emit(recorded[i] if i < len(recorded) else delta(i))

    def idle():
        while True:
            time.sleep(1)

    mode = cfg.get("mode", "frames")
    if mode == "die":
        sys.exit(1)
    if mode == "silent":
        idle()
    if mode == "garbage":
        sys.stdout.write("not json\n")
        sys.stdout.flush()
        idle()
    if mode in ("stall_after", "die_after"):
        frames(cfg.get("n", 1))
        if mode == "die_after":
            sys.exit(1)
        idle()
    if mode == "closed":
        frames(1)
        sys.stdout.write(json.dumps({"type": "terminal.closed"}) + "\n")
        sys.stdout.flush()
        sys.exit(0)
    # frames
    frames(len(recorded))
    interval = cfg.get("interval", 0.05)
    count = cfg.get("count")
    i = len(recorded)
    while count is None or i < len(recorded) + count:
        time.sleep(interval)
        emit(delta(i))
        i += 1
    idle()


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
