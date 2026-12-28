import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge.readers import usage

NOW = 1_800_000_000


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "usage.json")

    def write(self, obj, raw=None):
        with open(self.path, "w") as f:
            f.write(raw if raw is not None else json.dumps(obj))

    def reading(self, five=10, week=20, age=60, **extra):
        d = {"time": NOW - age, "five_hour_pct": five, "weekly_pct": week,
             "five_hour_resets_at": NOW + 100, "weekly_resets_at": NOW + 1000,
             "source": "claude-code-statusline"}
        d.update(extra)
        self.write(d)

    def test_ok(self):
        self.reading()
        s = usage.read_usage(self.path, NOW)
        self.assertEqual(s.state, "ok")
        self.assertEqual(s.at_floor, ())
        self.assertFalse(s.pause_recommended)
        self.assertEqual(s.age_seconds, 60)
        self.assertEqual(s.reading.weekly_pct, 20.0)
        self.assertEqual(s.reading.source, "claude-code-statusline")

    def test_floors(self):
        cases = [(79.9, 84.9, ()), (80, 0, ("five_hour",)), (0, 85, ("weekly",)),
                 (95, 99, ("weekly", "five_hour"))]
        for five, week, expect in cases:
            with self.subTest(five=five, week=week):
                self.reading(five, week)
                s = usage.read_usage(self.path, NOW)
                self.assertEqual(sorted(s.at_floor), sorted(expect))
                self.assertEqual(s.pause_recommended, bool(expect))

    def test_configurable_floors(self):
        self.reading(50, 50)
        s = usage.read_usage(self.path, NOW, weekly_floor=40, five_hour_floor=60)
        self.assertEqual(s.at_floor, ("weekly",))

    def test_null_percentage(self):
        self.reading(None, 90)
        s = usage.read_usage(self.path, NOW)
        self.assertEqual(s.at_floor, ("weekly",))

    def test_stale_boundary(self):
        self.reading(age=30 * 60)
        self.assertEqual(usage.read_usage(self.path, NOW).state, "ok")
        self.reading(age=30 * 60 + 1, weekly_pct=99)
        s = usage.read_usage(self.path, NOW)
        self.assertEqual(s.state, "stale")
        self.assertEqual(s.at_floor, ("weekly",))
        self.assertFalse(s.pause_recommended)  # unknown, never pauses on its own

    def test_future_time_is_stale(self):
        self.reading(age=-3600)
        self.assertEqual(usage.read_usage(self.path, NOW).state, "stale")

    def test_no_source(self):
        self.assertEqual(usage.read_usage(self.path, NOW).state, "no_source")
        bad = ["{oops", "[]", '{"time": "x", "weekly_pct": 1}', '{"time": 1}',
               '{"time": 1, "weekly_pct": -3}', '{"time": 1, "weekly_pct": true}',
               '{"time": 1, "weekly_pct": NaN}', ""]
        for raw in bad:
            with self.subTest(raw=raw):
                self.write(None, raw=raw)
                s = usage.read_usage(self.path, NOW)
                self.assertEqual(s.state, "no_source")
                self.assertIsNone(s.reading)
                self.assertTrue(s.problem)

    def test_binary_garbage(self):
        with open(self.path, "wb") as f:
            f.write(b"\xff\xfe\x00bad")
        self.assertEqual(usage.read_usage(self.path, NOW).state, "no_source")


if __name__ == "__main__":
    unittest.main()
