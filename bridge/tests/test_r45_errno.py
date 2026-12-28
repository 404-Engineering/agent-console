"""R45: make_server names errno values symbolically (macOS uses 49 and 48, Linux 99 and 98)."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import errno
import os
import tempfile
import unittest
from unittest import mock

from console_bridge import server as server_mod
from console_bridge.devices import Device, save_devices
from console_bridge.server import BindError, BridgeApp, make_server

from tests.test_server import SELF, StubWhois, make_config


class ErrnoNameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = make_config(self.tmp.name)
        save_devices(config.devices_path, [Device("Mac", "nMAC1CNTRL")], SELF)
        self.app = BridgeApp(config, whois=StubWhois())

    def _bind_raising(self, err):
        # Nothing is bound: the patched constructor raises the OSError directly.
        with mock.patch.object(server_mod, "BridgeHTTPServer", side_effect=err):
            with self.assertRaises(BindError) as cm:
                make_server(self.app)
        return str(cm.exception)

    def test_eaddrnotavail_gives_address_hint(self):
        msg = self._bind_raising(OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"))
        self.assertIn("not on this host", msg)
        self.assertNotIn("already in use", msg)

    def test_eaddrinuse_gives_port_hint(self):
        msg = self._bind_raising(OSError(errno.EADDRINUSE, "Address already in use"))
        self.assertIn("the port is already in use", msg)
        self.assertNotIn("not on this host", msg)

    def test_other_errno_gives_no_hint(self):
        other = errno.EACCES
        self.assertNotIn(other, (errno.EADDRNOTAVAIL, errno.EADDRINUSE))
        msg = self._bind_raising(OSError(other, "Permission denied"))
        self.assertNotIn("not on this host", msg)
        self.assertNotIn("already in use", msg)

    def test_raw_49_is_not_eaddrnotavail_on_linux(self):
        # 49 is EADDRNOTAVAIL on macOS only. Where it isn't, a raw 49 must get no hint,
        # which proves the code compares with the errno name, not the number.
        if errno.EADDRNOTAVAIL == 49:
            self.skipTest("EADDRNOTAVAIL is 49 on this platform (macOS)")
        msg = self._bind_raising(OSError(49, "raw 49"))
        self.assertNotIn("not on this host", msg)

    def test_raw_48_is_not_eaddrinuse_on_linux(self):
        if errno.EADDRINUSE == 48:
            self.skipTest("EADDRINUSE is 48 on this platform (macOS)")
        msg = self._bind_raising(OSError(48, "raw 48"))
        self.assertNotIn("already in use", msg)

    def test_macos_values_are_honoured(self):
        # Simulate macOS: EADDRNOTAVAIL=49, EADDRINUSE=48. The code must follow the
        # symbolic names, so a 49 gives the address hint and a 48 gives the port hint.
        # (The old hard-coded 99/98 would give no hint here.)
        with mock.patch.object(errno, "EADDRNOTAVAIL", 49), \
                mock.patch.object(errno, "EADDRINUSE", 48):
            msg49 = self._bind_raising(OSError(49, "macOS EADDRNOTAVAIL"))
            msg48 = self._bind_raising(OSError(48, "macOS EADDRINUSE"))
        self.assertIn("not on this host", msg49)
        self.assertIn("the port is already in use", msg48)

    def test_symbolic_names_are_what_the_code_compares(self):
        # The hints depend on the platform's own values, whatever they are.
        self.assertEqual(
            self._bind_raising(OSError(errno.EADDRNOTAVAIL, "x")).count("not on this host"), 1)
        self.assertEqual(
            self._bind_raising(OSError(errno.EADDRINUSE, "x")).count("already in use"), 1)


if __name__ == "__main__":
    unittest.main()
