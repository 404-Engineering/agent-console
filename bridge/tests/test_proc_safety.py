"""FX0: console_bridge.proc_safety, the one guarded path for any group or process signal.

Only children this test started are ever signalled (and the tripwire enforces that too).
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from console_bridge import proc_safety
from tests import _tripwire

BRIDGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(BRIDGE, "console_bridge")
HAVE_PROC = os.path.isdir("/proc/self")

WAIT_STDIN = "import sys; sys.stdin.read()"      # a child that exits when its stdin closes


def fake_popen(pid, returncode=None):
    """A real-typed Popen object that was never started, with a chosen pid. Never signalled:
    the helper must refuse it before any call (and the tripwire would raise anyway)."""
    p = proc_safety._POPEN.__new__(proc_safety._POPEN)
    p.pid = pid
    p.returncode = returncode
    p._child_created = True
    return p


def proc_stat(pid):
    """(state, ppid, pgrp) of pid from /proc, or None when it no longer exists."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            rest = f.read().rsplit(b")", 1)[1].split()
        return rest[0].decode(), int(rest[1]), int(rest[2])
    except (OSError, ValueError, IndexError):
        return None


def wait_for(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class RefusalTest(unittest.TestCase):
    """Every refusal happens before os.killpg: the real call is patched to fail the test."""

    def setUp(self):
        patcher = mock.patch.object(proc_safety.os, "killpg",
                                    side_effect=AssertionError("killpg must not be called"))
        self.killpg = patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, proc, sig=signal.SIGKILL, why=None):
        self.assertFalse(proc_safety.kill_child_group(proc, sig))
        self.killpg.assert_not_called()
        if why:
            self.assertIn(why, proc_safety.refusals[-1])

    def _fake(self, pid):
        p = fake_popen(pid)
        self.addCleanup(setattr, p, "_child_created", False)   # keep Popen.__del__ quiet
        return p

    def test_magicmock_proc_and_pid(self):
        self.refused(mock.MagicMock(), why="not a real subprocess.Popen")
        self.refused(mock.MagicMock(spec=subprocess.Popen), why="not a real subprocess.Popen")
        self.refused(self._fake(mock.MagicMock()), why="pid is not a plain int")

    def test_small_and_negative_pids(self):
        for pid in (0, 1, -1, -1000):
            self.refused(self._fake(pid))

    def test_bool_and_non_int_pids(self):
        for pid in (True, False, 2.0, "1234", None):
            self.refused(self._fake(pid), why="pid is not a plain int")

    def test_own_pid_and_own_group(self):
        self.refused(self._fake(os.getpid()), why="this process")
        self.refused(self._fake(os.getpgrp()))

    def test_not_started_by_us(self):
        p = fake_popen(os.getppid())
        p._child_created = False
        self.refused(p)

    def test_none_and_bad_signal(self):
        self.refused(None, why="no process")
        child = subprocess.Popen([sys.executable, "-I", "-c", WAIT_STDIN],
                                 stdin=subprocess.PIPE, start_new_session=True)
        try:
            self.refused(child, sig=True, why="signal is not an int")
            self.refused(child, sig="9", why="signal is not an int")
        finally:
            child.stdin.close()
            child.wait(10)

    def test_already_reaped(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
        child.wait(10)
        self.refused(child, why="already reaped")

    def test_child_without_its_own_group(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", WAIT_STDIN], stdin=subprocess.PIPE)
        try:
            self.refused(child, why="own process group")
        finally:
            child.stdin.close()
            child.wait(10)


@unittest.skipUnless(HAVE_PROC, "needs /proc to watch the grandchild")
class RealGroupKillTest(unittest.TestCase):
    def test_kills_child_and_grandchild_and_nothing_else(self):
        # The child starts a grandchild (same group), prints its pid, then waits.
        code = ("import subprocess, sys, time\n"
                "g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
                "print(g.pid, flush=True)\n"
                "time.sleep(60)\n")
        bystander = subprocess.Popen([sys.executable, "-I", "-c", WAIT_STDIN],
                                     stdin=subprocess.PIPE, start_new_session=True)
        child = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE,
                                 start_new_session=True)
        try:
            gpid = int(child.stdout.readline())
            st = proc_stat(gpid)
            self.assertIsNotNone(st)
            self.assertEqual((st[1], st[2]), (child.pid, child.pid))   # our grandchild, in the group
            self.assertTrue(proc_safety.kill_child_group(child, signal.SIGKILL))
            child.wait(10)
            self.assertEqual(child.returncode, -signal.SIGKILL)
            # The grandchild dies too (reaped by init / the subreaper once orphaned).
            self.assertTrue(wait_for(lambda: proc_stat(gpid) is None or proc_stat(gpid)[0] == "Z"
                                     or proc_stat(gpid)[2] != child.pid))
            # And nothing else: the bystander (its own group) and this process are untouched.
            self.assertIsNone(bystander.poll())
            self.assertTrue(_tripwire.child_alive(bystander.pid))
        finally:
            child.stdout.close()
            if child.returncode is None:
                proc_safety.kill_child_group(child, signal.SIGKILL)
                child.wait(10)
            bystander.stdin.close()
            bystander.wait(10)
        self.assertEqual(bystander.returncode, 0)            # it exited on its own

    def test_stop_child_terms_then_reaps(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                                 start_new_session=True)
        proc_safety.stop_child(child, grace=5.0)
        self.assertEqual(child.returncode, -signal.SIGTERM)
        proc_safety.stop_child(child)                         # already reaped: a no-op
        self.assertIn("already reaped", proc_safety.refusals[-1])

    def test_wait_exit_unreaped_keeps_the_zombie(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
        self.assertTrue(proc_safety.wait_exit_unreaped(child, 10))
        self.assertIsNone(child.returncode)                   # not reaped
        self.assertEqual(proc_stat(child.pid)[0], "Z")
        self.assertIsNone(proc_safety.check_child_group(child))
        child.wait(5)
        self.assertEqual(child.returncode, 0)

    def test_wait_exit_unreaped_times_out_on_a_running_child(self):
        child = subprocess.Popen([sys.executable, "-I", "-c", WAIT_STDIN], stdin=subprocess.PIPE,
                                 start_new_session=True)
        try:
            self.assertFalse(proc_safety.wait_exit_unreaped(child, 0.2))
            self.assertIsNone(child.returncode)
        finally:
            child.stdin.close()
            child.wait(10)


class SourceGrepTest(unittest.TestCase):
    """No signal is sent anywhere in console_bridge/ except through proc_safety."""
    FORBIDDEN = re.compile(r"os\.killpg\(|os\.kill\(|\bkillpg\b|\bpidfd_send_signal\b|"
                           r"\.send_signal\(|\.terminate\(\)|\.kill\(\)|from\s+os\s+import[^\n]*\bkill")

    def test_no_kill_outside_the_helper(self):
        hits = []
        for root, _dirs, files in os.walk(PKG):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                if path == os.path.join(PKG, "proc_safety.py"):
                    continue
                with open(path, encoding="utf-8") as f:
                    for n, line in enumerate(f, 1):
                        if self.FORBIDDEN.search(line):
                            hits.append("%s:%d: %s" % (os.path.relpath(path, BRIDGE), n,
                                                       line.strip()))
        self.assertEqual(hits, [])

    def test_helper_has_exactly_one_killpg_and_no_kill(self):
        with open(os.path.join(PKG, "proc_safety.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(len(re.findall(r"os\.killpg\(", src)), 1)
        self.assertEqual(re.findall(r"os\.kill\(", src), [])


if __name__ == "__main__":
    unittest.main()
