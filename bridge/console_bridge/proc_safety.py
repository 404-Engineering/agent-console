"""The one guarded path for sending a signal to a child process group (FX0).

Incident 2026-12-18: a test mocked `subprocess.Popen`; the bridge then sent SIGKILL to the
process group `proc.pid`, a MagicMock whose `__index__` is 1, and a group kill of 1 is a kill
of -1: every process of the user was killed.

Rules:
  * `kill_child_group` is the ONLY place in `console_bridge/` that calls `os.killpg`, and
    nothing in `console_bridge/` calls `os.kill`, `Popen.send_signal/terminate/kill` directly
    (a test greps for this).
  * It sends only to the process group of a child that this process started with
    `start_new_session=True` and has not yet reaped. Otherwise it logs the refusal, sends
    nothing and returns False. It never raises.
  * A child that has exited but not been reaped (a zombie) still holds its pid and its process
    group, so the group can still be signalled safely. Once reaped (`returncode` set), the pid
    may be reused by an unrelated process: refused.
"""
import logging
import os
import signal
import subprocess
import time

log = logging.getLogger("console_bridge.proc_safety")

# The real Popen class, even when the test tripwire has installed its recording subclass.
_POPEN = getattr(subprocess.Popen, "_fx0_base", subprocess.Popen)

refusals = []          # last refusal reasons (bounded), for tests and diagnostics
_REFUSALS_MAX = 50


def _refuse(proc, sig, reason):
    pid = getattr(proc, "pid", None) if proc is not None else None
    try:
        shown = repr(pid) if type(pid) is int else "<%s>" % type(pid).__name__
    except Exception:
        shown = "<?>"
    log.warning("refused to signal process group %s with %r: %s", shown, sig, reason)
    refusals.append(reason)
    del refusals[:-_REFUSALS_MAX]
    return False


def _parent_pid(pid):
    """The parent pid of `pid` from /proc (Linux), or None when /proc can't tell."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            data = f.read()
        return int(data.rsplit(b")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def check_child_group(proc):
    """Return None when `proc`'s process group may be signalled, else the refusal reason."""
    if proc is None:
        return "no process"
    if not issubclass(type(proc), _POPEN):         # type(), not isinstance: a spec'd mock lies
        return "not a real subprocess.Popen (%s)" % type(proc).__name__
    pid = getattr(proc, "pid", None)
    if type(pid) is not int:                       # not a bool, a mock, or anything with __index__
        return "pid is not a plain int (%s)" % type(pid).__name__
    if pid <= 1:
        return "pid %d is <= 1" % pid
    if pid == os.getpid():
        return "pid is this process"
    if pid == os.getpgrp():
        return "pid is this process's own process group"
    if getattr(proc, "_child_created", False) is not True:
        return "this process did not start that child"
    if proc.returncode is not None:
        return "child already reaped (pid may be reused)"
    try:
        pgid = os.getpgid(pid)
    except OSError as e:
        return "getpgid failed (%s)" % type(e).__name__
    if pgid != pid:
        return "child does not lead its own process group (start_new_session=True missing?)"
    if pgid == os.getpgrp():
        return "child's group is this process's own group"
    ppid = _parent_pid(pid)
    if ppid is not None and ppid != os.getpid():
        return "pid %d's parent is %d, not this process" % (pid, ppid)
    return None


def kill_child_group(proc, sig):
    """Send `sig` to the process group led by our unreaped child `proc`. True if sent.

    Refuses (logs, returns False, sends nothing) unless every check in `check_child_group`
    passes. Never raises."""
    if type(sig) is bool or not isinstance(sig, (int, signal.Signals)):
        return _refuse(proc, sig, "signal is not an int")
    try:
        reason = check_child_group(proc)
    except Exception as e:                       # a broken object: refuse, never send
        reason = "check failed (%s)" % type(e).__name__
    if reason is not None:
        return _refuse(proc, sig, reason)
    pid = proc.pid
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        # WB2: ESRCH means the group is already gone, the normal end after a child exits (e.g.
        # the cleanup SIGKILL in `stop_child`). Not a safety refusal: DEBUG only, and it is
        # not added to `refusals`. Nothing was sent.
        log.debug("process group %d already gone (signal %r not sent)", pid, sig)
        return False
    except OSError as e:
        return _refuse(proc, sig, "killpg failed (%s)" % type(e).__name__)
    return True


def wait_exit_unreaped(proc, timeout):
    """Wait up to `timeout` s for `proc` to exit WITHOUT reaping it, so its pid and process group
    stay reserved and `kill_child_group` stays safe. True once it has exited.

    Falls back to `proc.wait` (which reaps) where `os.waitid`/`WNOWAIT` are missing or the pid is
    not a plain int (a mock)."""
    pid = getattr(proc, "pid", None)
    if type(pid) is not int or pid <= 1 or not hasattr(os, "waitid") or \
            not hasattr(os, "WNOWAIT") or proc.returncode is not None:
        try:
            proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
    end = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                return True
        except ChildProcessError:                # already reaped elsewhere
            return proc.poll() is not None
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(delay, left))
        delay = min(delay * 2, 0.05)


def stop_child(proc, grace=2.0):
    """SIGTERM the child's group, wait `grace` s, then SIGKILL the group; then reap the child.
    Every signal goes through `kill_child_group`. Never raises."""
    if proc is None:
        return
    try:
        if not wait_exit_unreaped(proc, 0):
            kill_child_group(proc, signal.SIGTERM)
            if not wait_exit_unreaped(proc, grace):
                kill_child_group(proc, signal.SIGKILL)
                wait_exit_unreaped(proc, grace)
        else:
            # The leader is gone but unreaped: anything left in its group is cleaned up.
            kill_child_group(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    except Exception as e:
        log.warning("stop_child failed: %s", type(e).__name__)
