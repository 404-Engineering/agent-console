"""FX0: the test-wide kill tripwire (tests/_tripwire.py).

Every probe below uses signal 0 (an existence check that sends nothing), so even a broken
tripwire could not hurt anything; the tripwire must raise before the real call is made.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests import _tripwire
from tests._tripwire import TripwireError


class TripwireTest(unittest.TestCase):
    def setUp(self):
        # Never probe anything unless the wrappers are really in place.
        if not _tripwire.installed():
            self.fail("tripwire not installed")
        self.assertIs(os.killpg, _tripwire._killpg)
        self.assertIs(os.kill, _tripwire._kill)

    def test_killpg_1_raises(self):
        with mock.patch.object(_tripwire, "_real_killpg") as real:
            with self.assertRaises(TripwireError):
                os.killpg(1, 0)
            real.assert_not_called()

    def test_kill_minus_1_raises(self):
        with mock.patch.object(_tripwire, "_real_kill") as real:
            with self.assertRaises(TripwireError):
                os.kill(-1, 0)
            real.assert_not_called()

    def test_bad_targets_raise(self):
        targets = [0, 1, -1, -5, True, False, mock.MagicMock(), 2.0, "7", None,
                   os.getpid(), os.getppid(), os.getpgrp()]
        with mock.patch.object(_tripwire, "_real_kill") as rk, \
                mock.patch.object(_tripwire, "_real_killpg") as rkg:
            for t in targets:
                with self.assertRaises(TripwireError, msg=repr(t)):
                    os.kill(t, 0)
                with self.assertRaises(TripwireError, msg=repr(t)):
                    os.killpg(t, 0)
            rk.assert_not_called()
            rkg.assert_not_called()

    def test_untracked_child_raises_tracked_child_passes(self):
        code = "import sys; sys.stdin.read()"          # exits when its stdin closes
        # Started with the REAL Popen, so not recorded: the tripwire must refuse it.
        stray = _tripwire._real_popen([sys.executable, "-I", "-c", code], stdin=subprocess.PIPE)
        try:
            with self.assertRaises(TripwireError):
                os.kill(stray.pid, 0)
        finally:
            stray.stdin.close()
            stray.wait(10)
        # Started through subprocess.Popen (the recording subclass): allowed.
        child = subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.PIPE)
        try:
            self.assertIsInstance(child, _tripwire.TrackedPopen)
            self.assertIn(child.pid, _tripwire.started_pids())
            os.kill(child.pid, 0)                     # no exception
            self.assertTrue(_tripwire.child_alive(child.pid))
        finally:
            child.stdin.close()
            child.wait(10)
        self.assertFalse(_tripwire.child_alive(child.pid))

    def test_every_test_module_imports_the_tripwire(self):
        here = os.path.dirname(os.path.abspath(__file__))
        missing = []
        for name in sorted(os.listdir(here)):
            if name.startswith("test_") and name.endswith(".py"):
                with open(os.path.join(here, name)) as f:
                    if not any(line.startswith("import tests") for line in f):
                        missing.append(name)
        self.assertEqual(missing, [], "these test modules don't `import tests` (FX0 tripwire)")


if __name__ == "__main__":
    unittest.main()
