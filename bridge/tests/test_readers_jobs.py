import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from console_bridge.readers import jobs
from console_bridge.readers.jobs import CalendarEntry, Evidence, Job, Schedule

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
MON_FRI = frozenset(range(5))


def morning_job(**kw):
    sched = Schedule("America/New_York", (CalendarEntry(9, 35, MON_FRI),))
    return Job("sensitive-morning", "launchd", sched, None, **kw)


def ny(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=NY)


def start(run_id, at, expected=None):
    o = {"v": 1, "event": "start", "run_id": run_id, "at": at.isoformat()}
    if expected:
        o["expected_at"] = expected.isoformat()
    return json.dumps(o)


def end(run_id, at, code=0):
    return json.dumps({"v": 1, "event": "end", "run_id": run_id, "at": at.isoformat(), "exit_code": code})


def fires_of(*lines):
    fires, problems = jobs.parse_fire_records("\n".join(lines))
    assert not problems, problems
    return fires


# Thursday 2026-12-17 is the reference "expected" day; Friday 2026-12-18 follows.
E = ny(2026, 12, 18, 9, 35)


class ScheduleTests(unittest.TestCase):
    def test_weekend_skipped(self):
        j = morning_job()
        fri_after = ny(2026, 12, 18, 10, 0)
        self.assertEqual(j.schedule.next_after(fri_after), ny(2026, 12, 21, 9, 35))
        self.assertEqual(j.schedule.previous_fire(ny(2026, 12, 20, 12, 0)), E)  # Sunday -> Friday's fire
        got = j.schedule.fires_between(ny(2026, 12, 14, 0, 0), ny(2026, 12, 21, 23, 0))
        self.assertEqual([t.day for t in got], [14, 15, 16, 17, 18, 21])

    def test_fires_between_inclusive_and_empty(self):
        j = morning_job()
        self.assertEqual(j.schedule.fires_between(E, E), [E])
        self.assertEqual(j.schedule.fires_between(E + timedelta(seconds=1), E + timedelta(hours=5)), [])

    def test_dst_spring_forward(self):
        # US clocks change on Sunday 2027-03-14. Friday 03-12 is EST, Monday 03-15 is EDT.
        sched = morning_job().schedule
        nxt = sched.next_after(ny(2027, 3, 12, 16, 0))
        self.assertEqual(nxt, ny(2027, 3, 15, 9, 35))
        self.assertEqual(nxt.utcoffset(), timedelta(hours=-4))
        self.assertEqual(nxt.astimezone(UTC), datetime(2027, 3, 15, 13, 35, tzinfo=UTC))
        friday = sched.previous_fire(ny(2027, 3, 12, 16, 0))
        self.assertEqual(friday.astimezone(UTC), datetime(2027, 3, 12, 14, 35, tzinfo=UTC))
        # Gap between the two fires in real time is 3 days minus one hour.
        self.assertEqual(nxt.astimezone(UTC) - friday.astimezone(UTC), timedelta(days=3) - timedelta(hours=1))

    def test_dst_fall_back(self):
        sched = morning_job().schedule  # change on Sunday 2027-11-07
        fri = sched.previous_fire(ny(2027, 11, 5, 12, 0))
        mon = sched.next_after(ny(2027, 11, 5, 12, 0))
        self.assertEqual(fri.utcoffset(), timedelta(hours=-4))
        self.assertEqual(mon.utcoffset(), timedelta(hours=-5))
        self.assertEqual(mon.astimezone(UTC), datetime(2027, 11, 8, 14, 35, tzinfo=UTC))

    def test_daily_job_inside_the_spring_gap(self):
        # 02:30 does not exist on 2027-03-14; it fires at the real instant, 03:30 EDT, exactly once.
        daily = Schedule("America/New_York", (CalendarEntry(2, 30),))
        got = daily.fires_between(ny(2027, 3, 13, 0, 0), ny(2027, 3, 15, 12, 0))
        self.assertEqual(len(got), 3)
        self.assertEqual(got[1].astimezone(UTC), datetime(2027, 3, 14, 7, 30, tzinfo=UTC))
        self.assertEqual((got[1].hour, got[1].minute), (3, 30))

    def test_daily_job_fall_back_day_fires_once(self):
        daily = Schedule("America/New_York", (CalendarEntry(2, 30),))
        got = daily.fires_between(ny(2027, 11, 6, 12, 0), ny(2027, 11, 8, 12, 0))
        self.assertEqual(len(got), 2)

    def test_wildcard_and_nothing_due(self):
        hourly = Schedule("UTC", (CalendarEntry(None, 15),))
        t = datetime(2026, 12, 18, 10, 20, tzinfo=UTC)
        self.assertEqual(hourly.next_after(t), datetime(2026, 12, 18, 11, 15, tzinfo=UTC))
        never = Schedule("UTC", (CalendarEntry(1, 0, None, frozenset((31,)), frozenset((2,))),))
        self.assertIsNone(never.next_after(t, horizon_days=60))


class FireRecordTests(unittest.TestCase):
    def test_pairing(self):
        fires = fires_of(start("r1", E + timedelta(seconds=2), E), end("r1", E + timedelta(minutes=3), 0))
        self.assertEqual(len(fires), 1)
        f = fires[0]
        self.assertEqual((f.run_id, f.exit_code), ("r1", 0))
        self.assertEqual(f.expected_at, E)
        self.assertIsNotNone(f.ended_at)

    def test_open_orphan_and_skip(self):
        fires = fires_of(start("r1", E), end("zz", E + timedelta(hours=1), 2),
                         json.dumps({"v": 1, "event": "skip", "at": E.isoformat(), "reason": "late"}))
        self.assertEqual(len(fires), 3)
        self.assertTrue(any(f.skipped and f.reason == "late" for f in fires))
        self.assertTrue(any(f.started_at is None and f.exit_code == 2 for f in fires))

    def test_malformed_lines_reported(self):
        text = "\n".join([
            "not json", "[]", json.dumps({"v": 2, "event": "start"}),
            json.dumps({"v": 1, "event": "start", "run_id": "a", "at": "2026-12-18T09:35:00"}),  # no offset
            json.dumps({"v": 1, "event": "start", "at": E.isoformat()}),  # no run_id
            json.dumps({"v": 1, "event": "end", "run_id": "a", "at": E.isoformat()}),  # no exit code
            json.dumps({"v": 1, "event": "end", "run_id": "a", "at": E.isoformat(), "exit_code": "0"}),
            json.dumps({"v": 1, "event": "bogus", "at": E.isoformat()}),
            json.dumps({"v": 1, "event": "start", "run_id": "ok", "at": E.isoformat()}),
            json.dumps({"v": 1, "event": "start", "run_id": "ok", "at": E.isoformat()}),  # duplicate
            "",
        ])
        fires, problems = jobs.parse_fire_records(text)
        self.assertEqual(len(fires), 1)
        self.assertEqual([n for n, _ in problems], [1, 2, 3, 4, 5, 6, 7, 8, 10])

    def test_read_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(jobs.read_fire_records(os.path.join(tmp, "none.jsonl")), ([], []))
            p = os.path.join(tmp, "x.jsonl")
            with open(p, "w") as f:
                f.write(start("r1", E) + "\n" + end("r1", E + timedelta(minutes=1)) + "\n")
            fires, problems = jobs.read_fire_records(p)
            self.assertEqual((len(fires), problems), (1, []))
            with open(p, "wb") as f:
                f.write(b"\xff\xfe")
            self.assertTrue(jobs.read_fire_records(p)[1])


class StatusTests(unittest.TestCase):
    """Each case sits on Friday 2026-12-18; the previous fire is Thursday 12-17 09:35."""

    def status(self, now, *lines, job=None, prior_ok=True):
        prior = []
        if prior_ok:
            t = ny(2026, 12, 17, 9, 35, 3)
            prior = [start("p", t, ny(2026, 12, 17, 9, 35)), end("p", t + timedelta(minutes=5), 0)]
        fires = fires_of(*(prior + list(lines)))
        return jobs.job_status(job or morning_job(), fires, now)

    def test_ok(self):
        s = self.status(ny(2026, 12, 18, 10, 0), start("r", E + timedelta(seconds=3), E),
                        end("r", E + timedelta(minutes=4), 0))
        self.assertEqual((s.status, s.expected_at), ("ok", E))

    def test_running_and_stale_running(self):
        s = self.status(ny(2026, 12, 18, 9, 40), start("r", E + timedelta(seconds=3)))
        self.assertEqual(s.status, "running")
        s = self.status(ny(2026, 12, 18, 16, 0), start("r", E + timedelta(seconds=3)))
        self.assertEqual(s.status, "failed")
        self.assertIn("no end record", s.detail)

    def test_failed(self):
        s = self.status(ny(2026, 12, 18, 10, 0), start("r", E), end("r", E + timedelta(minutes=1), 3))
        self.assertEqual(s.status, "failed")
        self.assertIn("3", s.detail)

    def test_waiting_inside_grace_uses_previous_fire(self):
        s = self.status(ny(2026, 12, 18, 9, 40))
        self.assertEqual(s.status, "ok")
        self.assertIn("within grace", s.detail)
        s = self.status(ny(2026, 12, 18, 9, 40), prior_ok=False)  # Thursday has no record
        self.assertEqual(s.status, "missed")

    def test_grace_boundary(self):
        self.assertEqual(self.status(ny(2026, 12, 18, 9, 45)).status, "ok")           # exactly E + 10 min
        self.assertEqual(self.status(ny(2026, 12, 18, 9, 45, 1)).status, "missed")    # one second past

    def test_no_start_stays_missed(self):
        # Plan section 6: past grace with no evidence is missed, however long it stays quiet.
        for now in (ny(2026, 12, 18, 10, 0), ny(2026, 12, 18, 10, 35, 1), ny(2026, 12, 18, 15, 0)):
            self.assertEqual(self.status(now).status, "missed")

    def test_missed_becomes_late_when_evidence_turns_up(self):
        self.assertEqual(self.status(ny(2026, 12, 18, 10, 0)).status, "missed")
        s = self.status(ny(2026, 12, 18, 10, 30), start("r", ny(2026, 12, 18, 10, 10), E),
                        end("r", ny(2026, 12, 18, 10, 20), 0))
        self.assertEqual(s.status, "late")

    def test_late_then_failed_is_failed(self):
        s = self.status(ny(2026, 12, 18, 10, 30), start("r", ny(2026, 12, 18, 10, 10), E),
                        end("r", ny(2026, 12, 18, 10, 20), 1))
        self.assertEqual(s.status, "failed")

    def test_started_late_is_late_not_missed(self):
        s = self.status(ny(2026, 12, 18, 12, 0), start("r", ny(2026, 12, 18, 11, 0), E),
                        end("r", ny(2026, 12, 18, 11, 5), 0))
        self.assertEqual(s.status, "late")
        self.assertIn("late", s.detail)

    def test_skip_record_is_missed(self):
        skip = json.dumps({"v": 1, "event": "skip", "at": (E + timedelta(minutes=1)).isoformat(),
                           "expected_at": E.isoformat(), "reason": "late"})
        s = self.status(ny(2026, 12, 18, 9, 41), skip)
        self.assertEqual(s.status, "missed")
        self.assertIn("late", s.detail)

    def test_start_without_expected_at_matches_by_time(self):
        s = self.status(ny(2026, 12, 18, 10, 0), start("r", E - timedelta(seconds=20)),
                        end("r", E + timedelta(minutes=1), 0))
        self.assertEqual(s.status, "ok")

    def test_yesterdays_run_does_not_cover_today(self):
        s = self.status(ny(2026, 12, 18, 11, 0))  # only Thursday's records
        self.assertEqual(s.status, "missed")
        self.assertEqual(s.expected_at, E)

    def test_weekend_keeps_friday_result(self):
        fri = [start("r", E), end("r", E + timedelta(minutes=2), 0)]
        for now in (ny(2026, 12, 19, 9, 40), ny(2026, 12, 20, 9, 40), ny(2026, 12, 21, 9, 36)):
            with self.subTest(now=now):
                s = self.status(now, *fri)
                self.assertEqual(s.status, "ok")
                self.assertEqual(s.expected_at, E if now < ny(2026, 12, 21, 9, 35) else ny(2026, 12, 21, 9, 35))

    def test_weekend_is_not_missed(self):
        fri = [start("r", E), end("r", E + timedelta(minutes=2), 0)]
        s = self.status(ny(2026, 12, 20, 12, 0), *fri)
        self.assertEqual((s.status, s.expected_at), ("ok", E))

    def test_monday_after_missed_friday(self):
        s = self.status(ny(2026, 12, 21, 9, 36))   # Monday inside grace; Friday had no run
        self.assertEqual(s.status, "missed")       # falls back to Friday's outcome
        self.assertEqual(s.fire.expected_at, E)

    def test_dst_change_run_matches_new_offset(self):
        # Monday 2027-03-15 09:35 EDT is 13:35 UTC; a run at 13:36 UTC is on time, 14:36 UTC is not.
        e = ny(2027, 3, 15, 9, 35)
        job = morning_job()
        on_time = jobs.job_status(job, fires_of(start("r", datetime(2027, 3, 15, 13, 36, tzinfo=UTC)),
                                                end("r", datetime(2027, 3, 15, 13, 40, tzinfo=UTC))),
                                  datetime(2027, 3, 15, 14, 0, tzinfo=UTC))
        self.assertEqual((on_time.status, on_time.expected_at), ("ok", e))
        # Friday's fire is 14:35 UTC (EST). A run at 14:36 UTC Monday is an hour late for Monday's fire.
        late = jobs.job_status(job, fires_of(start("r", datetime(2027, 3, 15, 14, 36, tzinfo=UTC), e),
                                             end("r", datetime(2027, 3, 15, 14, 40, tzinfo=UTC))),
                               datetime(2027, 3, 15, 15, 0, tzinfo=UTC))
        self.assertEqual(late.status, "late")
        # No record at all, evaluated at 13:50 UTC = 09:50 EDT: past grace -> missed.
        none = jobs.job_status(job, [], datetime(2027, 3, 15, 13, 50, tzinfo=UTC))
        self.assertEqual((none.status, none.expected_at), ("missed", e))

    def test_naive_now_rejected(self):
        with self.assertRaises(ValueError):
            jobs.job_status(morning_job(), [], datetime(2026, 12, 18, 10, 0))

    def test_no_schedule(self):
        j = Job("x", "session-cron", None, None)
        now = ny(2026, 12, 18, 10, 0)
        self.assertEqual(jobs.job_status(j, [], now).status, "ok")
        self.assertEqual(jobs.job_status(j, fires_of(start("r", E), end("r", E, 1)), now).status, "failed")
        self.assertEqual(jobs.job_status(j, fires_of(start("r", E)), E + timedelta(minutes=1)).status, "running")


class EvidenceTests(unittest.TestCase):
    def test_systemd_timestamps_stand_in_for_fire_records(self):
        ev = Evidence("systemd", last_started_at=E.astimezone(UTC) + timedelta(seconds=1),
                      last_ended_at=E.astimezone(UTC) + timedelta(minutes=2), last_exit_code=0)
        job = morning_job(evidence=ev)
        self.assertEqual(jobs.job_status(job, [], ny(2026, 12, 18, 11, 0)).status, "ok")
        bad = Evidence("systemd", last_started_at=E.astimezone(UTC), last_ended_at=E.astimezone(UTC), last_exit_code=2)
        self.assertEqual(jobs.job_status(morning_job(evidence=bad), [], ny(2026, 12, 18, 11, 0)).status, "failed")
        run = Evidence("systemd", last_started_at=E.astimezone(UTC), running=True)
        self.assertEqual(jobs.job_status(morning_job(evidence=run), [], ny(2026, 12, 18, 9, 50)).status, "running")

    def test_launchd_counters_are_a_fallback_only(self):
        now = ny(2026, 12, 18, 11, 0)
        failed = Job("x", "launchd", morning_job().schedule, None, evidence=Evidence("launchd", last_exit_code=78, runs=3))
        s = jobs.job_status(failed, [], now)
        self.assertEqual(s.status, "failed")
        running = Job("x", "launchd", morning_job().schedule, None, evidence=Evidence("launchd", running=True, runs=1))
        self.assertEqual(jobs.job_status(running, [], now).status, "running")
        quiet = Job("x", "launchd", morning_job().schedule, None, evidence=Evidence("launchd", last_exit_code=0, runs=1))
        self.assertEqual(jobs.job_status(quiet, [], now).status, "missed")  # no timestamped proof
        # A good fire record wins over a bad launchd counter.
        ok = fires_of(start("r", E), end("r", E + timedelta(minutes=1), 0))
        self.assertEqual(jobs.job_status(failed, ok, now).status, "ok")


if __name__ == "__main__":
    unittest.main()
