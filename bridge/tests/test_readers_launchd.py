import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import plistlib
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from console_bridge.readers import launchd

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "readers")
NY = ZoneInfo("America/New_York")


def read(name, mode="rb"):
    with open(os.path.join(FIX, name), mode) as f:
        return f.read()


class PlistTests(unittest.TestCase):
    def test_morning_weekdays(self):
        job = launchd.parse_plist(read("com.example.sensitive-morning.plist"))
        self.assertEqual(job.label, "com.example.sensitive-morning")
        self.assertEqual(job.kind, "launchd")
        self.assertEqual(job.command[-1], "morning")
        self.assertEqual(job.schedule.describe(), "09:35 Mon-Fri New York")
        # Friday 2026-12-18 10:00 -> next is Monday 2026-12-21 09:35
        now = datetime(2026, 12, 18, 10, 0, tzinfo=NY)
        nxt = launchd.parse_plist(read("com.example.sensitive-morning.plist"), now).next_expected_at
        self.assertEqual(nxt, datetime(2026, 12, 21, 9, 35, tzinfo=NY))

    def test_close_and_daily(self):
        close = launchd.parse_plist(read("com.example.sensitive-close.plist"))
        self.assertEqual(close.schedule.describe(), "16:05 Mon-Fri New York")
        backup = launchd.parse_plist(read("com.example.vps-backup.plist"),
                                     datetime(2026, 12, 18, 3, 0, tzinfo=NY))
        self.assertEqual(backup.schedule.describe(), "02:30 daily New York")
        self.assertEqual(backup.next_expected_at, datetime(2026, 12, 19, 2, 30, tzinfo=NY))

    def test_sunday_is_zero_or_seven(self):
        for wd in (0, 7):
            data = plistlib.dumps({"Label": "x", "StartCalendarInterval": {"Weekday": wd, "Hour": 1, "Minute": 0}})
            job = launchd.parse_plist(data, datetime(2026, 12, 18, 0, 0, tzinfo=NY))
            self.assertEqual(job.next_expected_at, datetime(2026, 12, 20, 1, 0, tzinfo=NY))  # a Sunday

    def test_no_calendar(self):
        job = launchd.parse_plist(plistlib.dumps({"Label": "x", "StartInterval": 300}))
        self.assertIsNone(job.schedule)

    def test_bad_plists(self):
        bad = [b"not a plist", plistlib.dumps([1]), plistlib.dumps({"Foo": 1}),
               plistlib.dumps({"Label": "x", "StartCalendarInterval": []}),
               plistlib.dumps({"Label": "x", "StartCalendarInterval": {"Hour": 25}}),
               plistlib.dumps({"Label": "x", "StartCalendarInterval": {"Weekday": 9}}),
               plistlib.dumps({"Label": "x", "StartCalendarInterval": {"Bogus": 1}}),
               plistlib.dumps({"Label": "x", "StartCalendarInterval": [3]}),
               plistlib.dumps({"Label": "x", "ProgramArguments": "ls"})]
        for data in bad:
            with self.subTest(data=data[:40]):
                with self.assertRaises(launchd.LaunchdError):
                    launchd.parse_plist(data)


class PrintTests(unittest.TestCase):
    def test_ok(self):
        ev = launchd.parse_launchctl_print(read("launchctl-print-morning.txt", "r"))
        self.assertEqual((ev.runs, ev.last_exit_code, ev.running), (1, 0, False))

    def test_failed_running_new(self):
        ev = launchd.parse_launchctl_print(read("launchctl-print-failed.txt", "r"))
        self.assertEqual((ev.runs, ev.last_exit_code), (3, 78))
        self.assertTrue(launchd.parse_launchctl_print(read("launchctl-print-running.txt", "r")).running)
        ev = launchd.parse_launchctl_print(read("launchctl-print-new.txt", "r"))
        self.assertEqual((ev.runs, ev.last_exit_code), (0, None))

    def test_garbage(self):
        for text in ("", "Could not find service", "foo = bar", None):
            with self.subTest(text=text):
                with self.assertRaises(launchd.LaunchdError):
                    launchd.parse_launchctl_print(text)


if __name__ == "__main__":
    unittest.main()
