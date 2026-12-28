import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import stat
import tempfile
import unittest

from console_bridge.alerts import (AlertStore, filter_push_text, looks_secret, RESOLVED_KEEP_S,
                                   URGENT)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "sub", "alerts.json")

    def test_open_dedupes_by_key(self):
        s = AlertStore(self.path)
        a, created = s.open("linux", "gone", "t1", URGENT, 100, "x")
        b, created2 = s.open("linux", "gone", "t1", URGENT, 200, "y")
        self.assertTrue(created)
        self.assertFalse(created2)
        self.assertIs(a, b)
        self.assertEqual(b.opened_at, 100)
        self.assertEqual(len(s.open_alerts()), 1)

    def test_resolve_and_reopen(self):
        s = AlertStore(self.path)
        s.open("linux", "gone", "t1", URGENT, 100)
        self.assertTrue(s.resolve(("linux", "gone", "t1"), 150))
        self.assertFalse(s.resolve(("linux", "gone", "t1"), 160))
        self.assertEqual(s.open_alerts(), [])
        self.assertEqual(len(s.recent(200)), 1)
        a, created = s.open("linux", "gone", "t1", URGENT, 300)
        self.assertTrue(created)
        self.assertEqual(a.push_count, 0)
        self.assertIsNone(a.resolved_at)

    def test_acknowledge(self):
        s = AlertStore(self.path)
        s.open("linux", "gone", "t1", URGENT, 100)
        self.assertTrue(s.acknowledge(("linux", "gone", "t1"), "iPhone"))
        self.assertEqual(s.get(("linux", "gone", "t1")).acknowledged_by, "iPhone")
        self.assertFalse(s.acknowledge(("linux", "gone", "nope"), "iPhone"))

    def test_recent_keeps_seven_days_and_prune(self):
        s = AlertStore(self.path)
        s.open("linux", "gone", "t1", URGENT, 0)
        s.resolve(("linux", "gone", "t1"), 10)
        self.assertEqual(len(s.recent(10 + RESOLVED_KEEP_S)), 1)
        self.assertEqual(len(s.recent(11 + RESOLVED_KEEP_S)), 0)
        self.assertEqual(s.prune(10 + RESOLVED_KEEP_S), 0)
        self.assertEqual(s.prune(11 + RESOLVED_KEEP_S), 1)
        self.assertIsNone(s.get(("linux", "gone", "t1")))

    def test_persists_across_restart_with_mode_0600(self):
        s = AlertStore(self.path)
        s.open("linux", "missed_job", "j", URGENT, 100, "job missed", "sensitive")
        s.mark_pushed([("linux", "missed_job", "j")], 130)
        s.record_push("linux", 130)
        s.acknowledge(("linux", "missed_job", "j"), "iPad")
        s2 = AlertStore(self.path)
        a = s2.get(("linux", "missed_job", "j"))
        self.assertEqual((a.push_count, a.last_pushed_at, a.acknowledged_by, a.department),
                         (1, 130, "iPad", "sensitive"))
        self.assertEqual(s2.pushes_since("linux", 140, 600), 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.path)) if f.endswith(".tmp")], [])

    def test_batch_writes_once(self):
        s = AlertStore(self.path)
        with s.batch():
            s.open("linux", "gone", "t1", URGENT, 1)
            self.assertFalse(os.path.exists(self.path))
        self.assertTrue(os.path.exists(self.path))

    def test_corrupt_file_starts_empty_and_is_kept(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{nope")
        s = AlertStore(self.path)
        self.assertEqual(s.open_alerts(), [])
        self.assertIsNotNone(s.load_problem)
        self.assertTrue(os.path.exists(self.path + ".bad"))

    def test_bad_severity_refused(self):
        with self.assertRaises(ValueError):
            AlertStore(self.path).open("linux", "gone", "t", "loud", 1)

    def test_pushes_since_window(self):
        s = AlertStore(self.path)
        s.record_push("linux", 0)
        s.record_push("linux", 500)
        self.assertEqual(s.pushes_since("linux", 600, 600), 1)
        self.assertEqual(s.pushes_since("linux", 599, 600), 2)
        self.assertEqual(s.pushes_since("mac", 599, 600), 0)


class FilterTests(unittest.TestCase):
    def test_plain_text_passes(self):
        self.assertEqual(filter_push_text("sensitive: agent session gone"), "sensitive: agent session gone")

    def test_first_line_only(self):
        self.assertEqual(filter_push_text("one\ntwo"), "one")

    def test_empty(self):
        self.assertEqual(filter_push_text(""), "")
        self.assertEqual(filter_push_text(None), "")
        self.assertEqual(filter_push_text("  \n "), "")

    def test_secret_lines_dropped(self):
        for bad in ("-----BEGIN OPENSSH PRIVATE KEY-----", "key sk-ant-api03-abc", "tskey-auth-kABC123",
                    "token glpat-xxxxxxxxxxxxxxxxxxxx", "ghp_abcdefghij1234567890",
                    "x" * 32, "A1b2" * 12, "AKIAABCDEFGHIJKLMNOP"):
            self.assertTrue(looks_secret(bad), bad)
            self.assertEqual(filter_push_text("see " + bad), "", bad)

    def test_long_line_truncated(self):
        out = filter_push_text("word " * 100)
        self.assertLessEqual(len(out), 120)
        self.assertTrue(out.endswith("…"))


if __name__ == "__main__":
    unittest.main()
