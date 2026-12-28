import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
"""RW1: the stream `snapshot` carries `read_only` (loopback server, temp dirs)."""
import dataclasses
import unittest

from tests.test_streaming import ServerStreamBase


class SnapshotReadOnlyTests(ServerStreamBase):
    def test_read_only_default_true(self):
        self.assertTrue(self.config.read_only)
        c, snap = self.open_client()
        self.assertIs(snap["read_only"], True)

    def test_read_write_snapshot_says_false(self):
        self.app.config = dataclasses.replace(self.config, read_only=False)   # frozen dataclass
        c, snap = self.open_client()
        self.assertIs(snap["read_only"], False)

    def test_resnapshot_carries_read_only(self):
        c, snap = self.open_client()
        c.send_json({"op": "resnapshot"})
        again = c.recv_json(type="snapshot")
        self.assertIsNotNone(again)
        self.assertIs(again["read_only"], True)
        self.assertNotIn("paused", again)


if __name__ == "__main__":
    unittest.main()
