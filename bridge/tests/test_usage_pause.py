import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import stat
import tempfile
import unittest

from console_bridge.alerts import AlertStore
from console_bridge.readers.usage import (PauseFlag, UsageReading, UsageStatus, is_paused, read_pause,
                                          read_usage)
from console_bridge.watcher import Snapshot, Watcher

NOW = 1_000_000.0


def status(five=None, weekly=None, state="ok", taken=NOW - 60):
    r = UsageReading(taken, five, weekly, None, None, "test")
    hit = tuple(n for n, p, f in (("weekly", weekly, 85), ("five_hour", five, 80)) if p is not None and p >= f)
    return UsageStatus(state, r, NOW - taken, hit, bool(hit) and state == "ok")


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, server, title, priority, text, now=None):
        self.sent.append((title, priority, text))
        return True


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "state", "usage-pause")
        self.flag = PauseFlag(self.path)

    def test_not_paused_by_default(self):
        self.assertFalse(is_paused(self.path))
        self.assertFalse(self.flag.is_paused())
        self.assertIsNone(read_pause(self.path))

    def test_five_hour_floor_sets_flag_with_contents(self):
        self.assertEqual(self.flag.apply(status(five=80.0, weekly=10), NOW), "set")
        self.assertTrue(is_paused(self.path))
        c = read_pause(self.path)
        self.assertEqual(c["floors"], ["five_hour"])
        self.assertEqual(c["reading_time"], NOW - 60)
        self.assertIn("5-hour 80%", c["reason"])

    def test_weekly_floor_at_85(self):
        self.assertIsNone(self.flag.apply(status(five=10, weekly=84.9), NOW))
        self.assertFalse(is_paused(self.path))
        self.assertEqual(self.flag.apply(status(five=10, weekly=85), NOW), "set")
        self.assertEqual(read_pause(self.path)["floors"], ["weekly"])

    def test_clears_only_when_both_under_and_fresh(self):
        self.flag.apply(status(five=90, weekly=90), NOW)
        self.assertEqual(read_pause(self.path)["floors"], ["weekly", "five_hour"])
        self.assertEqual(self.flag.apply(status(five=90, weekly=50), NOW), "updated")   # one floor left
        self.assertTrue(is_paused(self.path))
        self.assertEqual(read_pause(self.path)["floors"], ["five_hour"])
        self.assertEqual(self.flag.apply(status(five=79.9, weekly=84.9), NOW), "cleared")
        self.assertFalse(is_paused(self.path))
        self.assertIsNone(self.flag.apply(status(five=1, weekly=1), NOW))               # already clear

    def test_stale_reading_never_sets(self):
        s = status(five=99, weekly=99, state="stale", taken=NOW - 3600)
        self.assertIsNone(self.flag.apply(s, NOW))
        self.assertFalse(is_paused(self.path))

    def test_stale_reading_never_clears(self):
        self.flag.apply(status(five=99), NOW)
        s = status(five=1, weekly=1, state="stale", taken=NOW - 3600)
        self.assertIsNone(self.flag.apply(s, NOW))
        self.assertTrue(is_paused(self.path))

    def test_no_source_or_none_leaves_flag_alone(self):
        self.flag.apply(status(five=99), NOW)
        self.assertIsNone(self.flag.apply(UsageStatus("no_source", None, None, (), False, "file missing"), NOW))
        self.assertIsNone(self.flag.apply(None, NOW))
        self.assertTrue(is_paused(self.path))

    def test_repeated_identical_reading_does_not_rewrite(self):
        self.flag.apply(status(five=99), NOW)
        before = os.stat(self.path).st_mtime_ns
        self.assertIsNone(self.flag.apply(status(five=99), NOW + 15))
        self.assertEqual(os.stat(self.path).st_mtime_ns, before)

    def test_unreadable_flag_still_counts_as_paused(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{garbage")
        self.assertTrue(is_paused(self.path))
        self.assertEqual(read_pause(self.path)["reason"], "unreadable flag")

    def test_flag_file_mode_and_no_temp_files_left(self):
        self.flag.apply(status(five=99), NOW)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["usage-pause"])

    def test_works_with_real_reader_and_stale_age(self):
        up = os.path.join(self.tmp.name, "usage.json")
        with open(up, "w") as f:
            json.dump({"time": NOW - 10, "five_hour_pct": 81, "weekly_pct": 5, "source": "t"}, f)
        self.assertEqual(self.flag.apply(read_usage(up, NOW), NOW), "set")
        self.assertIsNone(self.flag.apply(read_usage(up, NOW + 31 * 60), NOW + 31 * 60))   # now stale
        self.assertTrue(is_paused(self.path))


class WatcherFlagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "usage-pause")
        self.store = AlertStore(os.path.join(self.tmp.name, "alerts.json"))
        self.n = Notifier()
        self.w = Watcher("linux", self.store, self.n, pause_flag=PauseFlag(self.path))

    def tick(self, s, now):
        self.w.tick(Snapshot("linux", usage=s), now)

    def test_floor_opens_one_normal_alert_and_sets_flag_then_both_clear(self):
        self.tick(status(five=85), NOW)
        self.assertTrue(is_paused(self.path))
        self.assertEqual([(a.kind, a.severity) for a in self.store.open_alerts()], [("usage_floor", "normal")])
        self.tick(status(five=86), NOW + 40)
        self.tick(status(five=86), NOW + 80)
        self.assertEqual(len(self.n.sent), 1)                      # pushed once
        self.assertEqual(self.n.sent[0][1], "default")
        self.tick(status(five=10, weekly=10), NOW + 120)
        self.assertFalse(is_paused(self.path))
        self.assertEqual(self.store.open_alerts(), [])

    def test_stale_reading_changes_neither_flag_nor_alert(self):
        self.tick(status(five=85), NOW)
        self.tick(status(five=1, state="stale", taken=NOW - 7200), NOW + 60)
        self.assertTrue(is_paused(self.path))
        self.assertEqual(len(self.store.open_alerts()), 1)

    def test_unwritable_flag_does_not_stop_alerts(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        open(blocker, "w").close()
        w = Watcher("linux", self.store, self.n, pause_flag=PauseFlag(os.path.join(blocker, "sub", "flag")))
        w.tick(Snapshot("linux", usage=status(five=90)), NOW)
        self.assertEqual(len(self.store.open_alerts()), 1)


if __name__ == "__main__":
    unittest.main()
