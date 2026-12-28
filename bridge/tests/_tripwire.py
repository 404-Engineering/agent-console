"""FX0 test-wide tripwire: no test may signal a process the test run did not start itself.

Installed by `tests/__init__.py`, which every test module imports (`import tests`), so it is
active for `unittest discover` (with or without `-t`) and for single-module runs alike.

Incident 2026-12-18: a test mocked `subprocess.Popen`, the code under test called
`os.killpg(proc.pid, SIGKILL)` with a MagicMock pid, MagicMock's `__index__` returned 1, and
`killpg(1, SIGKILL)` became `kill(-1, SIGKILL)`: every process of the user died.

For the whole test run `os.kill` and `os.killpg` are replaced by wrappers that RAISE
`TripwireError` (and send nothing) when the target:
  * is not a plain int (a bool, a mock, anything with `__index__`), or is <= 1;
  * is this process, its parent, or this process's own process group;
  * is not a child the test run itself started. Every pid created through `subprocess.Popen`
    is recorded by a small Popen subclass installed in the same place.
"""
import os
import subprocess
import sys
import threading

_MARK = "_fx0_tripwire"


class TripwireError(AssertionError):
    """A test tried to signal a process it may not signal. Nothing was sent."""


_lock = threading.Lock()
_started = set()          # pids of every child the test run started through subprocess.Popen
trips = []                # (function, target, signal, reason) for every refusal

_real_kill = getattr(os.kill, "_fx0_real", os.kill)
_real_killpg = getattr(os.killpg, "_fx0_real", os.killpg)
_real_popen = getattr(subprocess.Popen, "_fx0_base", subprocess.Popen)


def started_pids():
    with _lock:
        return frozenset(_started)


def _record(pid):
    if type(pid) is int and pid > 1:
        with _lock:
            _started.add(pid)


def _check(func, target, sig):
    """Raise TripwireError unless `target` is a child this test run started."""
    reason = None
    if type(target) is not int:
        reason = "target is not a plain int (%s)" % type(target).__name__
    elif target <= 1:
        reason = "target %d is <= 1" % target
    elif target == os.getpid():
        reason = "target is this process"
    elif target == os.getppid():
        reason = "target is this process's parent"
    elif target == os.getpgrp():
        reason = "target is this process's own process group"
    else:
        with _lock:
            known = target in _started
        if not known:
            reason = "target %d is not a child this test run started" % target
    if reason is not None:
        trips.append((func, repr(target), repr(sig), reason))
        msg = "FX0 TRIPWIRE: refused %s(%r, %r): %s" % (func, target, sig, reason)
        try:
            sys.stderr.write(msg + "\n")
        except Exception:
            pass
        raise TripwireError(msg)


def _kill(pid, sig, /):
    _check("os.kill", pid, sig)
    return _real_kill(pid, sig)


def _killpg(pgid, sig, /):
    _check("os.killpg", pgid, sig)
    return _real_killpg(pgid, sig)


_kill._fx0_real = _real_kill
_killpg._fx0_real = _real_killpg


class TrackedPopen(_real_popen):
    """subprocess.Popen that records the pid of every child it starts."""
    _fx0_base = _real_popen

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _record(getattr(self, "pid", None))


def child_alive(pid):
    """True while `pid` (a child this test run started) exists. Signal 0 through the tripwire:
    it raises for any pid the run did not start."""
    try:
        _kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def install():
    """Install the wrappers (idempotent). Returns True when they are in place."""
    if not getattr(os, _MARK, False):
        os.kill = _kill
        os.killpg = _killpg
        subprocess.Popen = TrackedPopen
        setattr(os, _MARK, True)
    return installed()


def installed():
    return (getattr(os.kill, "_fx0_real", None) is not None
            and getattr(os.killpg, "_fx0_real", None) is not None
            and getattr(subprocess.Popen, "_fx0_base", None) is not None)
