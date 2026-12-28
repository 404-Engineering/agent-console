import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from console_bridge.readers import systemd

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "readers")
UTC = timezone.utc
NY = ZoneInfo("America/New_York")


def read(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


class ListTimersTests(unittest.TestCase):
    def test_parse(self):
        timers = systemd.parse_list_timers(read("list-timers.json"))
        self.assertEqual(len(timers), 2)
        t = timers[0]
        self.assertEqual(t.label, "example-cache-clean")
        self.assertEqual(t.next_at, datetime.fromtimestamp(1797642565.973944, tz=UTC))
        self.assertEqual(t.activates, "example-cache-clean.service")
        self.assertIsNone(timers[1].next_at)
        self.assertIsNone(timers[1].last_at)

    def test_empty_and_bad(self):
        self.assertEqual(systemd.parse_list_timers("[]"), [])
        for text in ("", "nope", "{}", "[1]", '[{"next": 1}]', '[{"unit":"a.timer","next":-5}]',
                     '[{"unit":"a.timer","next":"x"}]'):
            with self.subTest(text=text):
                with self.assertRaises(systemd.SystemdError):
                    systemd.parse_list_timers(text)

    def test_job_mapping(self):
        info = systemd.parse_list_timers(read("list-timers.json"))[0]
        job = systemd.timer_to_job(info)
        self.assertEqual((job.kind, job.label, job.next_expected_at), ("systemd", "example-cache-clean", info.next_at))


class ShowTests(unittest.TestCase):
    def test_evidence_ok(self):
        ev = systemd.parse_service_evidence(read("show-service-ok.txt"))
        self.assertEqual(ev.last_started_at, datetime(2026, 12, 18, 14, 35, 1, tzinfo=UTC))  # 09:35:01 EST
        self.assertEqual(ev.last_exit_code, 0)
        self.assertFalse(ev.running)

    def test_evidence_failed(self):
        ev = systemd.parse_service_evidence(read("show-service-failed.txt"))
        self.assertEqual(ev.last_exit_code, 3)

    def test_failed_without_status_is_nonzero(self):
        ev = systemd.parse_service_evidence(
            "ActiveState=failed\nResult=timeout\nExecMainStartTimestamp=Fri 2026-12-18 14:35:01 UTC\nExecMainStatus=0\n")
        self.assertEqual(ev.last_exit_code, 1)

    def test_running_and_never_run(self):
        ev = systemd.parse_service_evidence(
            "ActiveState=activating\nResult=success\nExecMainStartTimestamp=Fri 2026-12-18 14:35:01 UTC\nExecMainStatus=0\n")
        self.assertTrue(ev.running)
        ev = systemd.parse_service_evidence(
            "ActiveState=inactive\nResult=success\nExecMainStartTimestamp=\nExecMainExitTimestamp=\nExecMainStatus=0\n")
        self.assertIsNone(ev.last_started_at)
        self.assertIsNone(ev.last_exit_code)

    def test_bad_show(self):
        for text in ("garbage line", "Result=success\n"):
            with self.subTest(text=text):
                with self.assertRaises(systemd.SystemdError):
                    systemd.parse_service_evidence(text)

    def test_timestamps(self):
        self.assertEqual(systemd.parse_timestamp("Mon 2026-07-06 09:35:00 EDT"),
                         datetime(2026, 7, 6, 13, 35, tzinfo=UTC))
        self.assertEqual(systemd.parse_timestamp("2026-07-06 09:35:00 America/New_York"),
                         datetime(2026, 7, 6, 13, 35, tzinfo=UTC))
        self.assertEqual(systemd.parse_timestamp("Mon 2026-07-06 09:35:00 XYZ", "America/New_York"),
                         datetime(2026, 7, 6, 13, 35, tzinfo=UTC))
        for empty in ("", "n/a", None):
            self.assertIsNone(systemd.parse_timestamp(empty))
        with self.assertRaises(systemd.SystemdError):
            systemd.parse_timestamp("yesterday")

    def test_timer_calendar(self):
        sched = systemd.parse_timer_calendars(read("show-timer.txt"))
        self.assertEqual(sched.tz, "America/New_York")
        self.assertEqual(sched.describe(), "09:35 Mon-Fri New York")
        nxt = sched.next_after(datetime(2026, 12, 18, 10, 0, tzinfo=NY))
        self.assertEqual(nxt, datetime(2026, 12, 21, 9, 35, tzinfo=NY))

    def test_on_calendar_forms(self):
        self.assertEqual(systemd.parse_on_calendar("*-*-* 02:30:00").describe(), "02:30 daily UTC")
        self.assertEqual(systemd.parse_on_calendar("daily", "UTC").describe(), "00:00 daily UTC")
        self.assertEqual(systemd.parse_on_calendar("Mon,Wed *-*-* 08:00").describe(), "08:00 Mon,Wed UTC")
        for expr in ("hourly", "*-*-01 02:00", "weekly", "Foo *-*-* 09:00", "*-*-* 25:00", "*-*-* 09:00 Not/AZone"):
            with self.subTest(expr=expr):
                self.assertIsNone(systemd.parse_on_calendar(expr))

    def test_run_show_rejects_odd_unit(self):
        with self.assertRaises(systemd.SystemdError):
            systemd.run_show("a b; rm", ["Result"])


if __name__ == "__main__":
    unittest.main()
