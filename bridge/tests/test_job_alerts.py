"""W2: job alerts end to end (job_status -> JobCondition -> Watcher), duplicate fires,
session crons, departments' `jobs` mapping. Time is always passed in."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from console_bridge.alerts import AlertStore
from console_bridge.readers import jobs
from console_bridge.readers.departments import (DepartmentError, department_for_job,
                                                job_department_map, parse_departments)
from console_bridge.readers.jobs import CalendarEntry, Job, Schedule
from console_bridge.watcher import Snapshot, Watcher, job_condition, session_cron_condition

NY = ZoneInfo("America/New_York")
MON_FRI = frozenset(range(5))


def ny(d, h, mi, s=0):
    return datetime(2026, 12, d, h, mi, s, tzinfo=NY)


def line_start(rid, at, exp=None):
    o = {"v": 1, "event": "start", "run_id": rid, "at": at.isoformat()}
    if exp:
        o["expected_at"] = exp.isoformat()
    return json.dumps(o)


def line_end(rid, at, code=0):
    return json.dumps({"v": 1, "event": "end", "run_id": rid, "at": at.isoformat(), "exit_code": code})


def fires_of(*lines):
    f, problems = jobs.parse_fire_records("\n".join(lines))
    assert not problems, problems
    return f


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, server, title, priority, text, now=None):
        self.sent.append((server, title, priority, text))
        return True


E = ny(18, 9, 35)          # Friday 2026-12-18 09:35 New York
SENSITIVE = "sensitive-team"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AlertStore(os.path.join(self.tmp.name, "alerts.json"))
        self.notifier = Notifier()
        self.resolved = []
        self.w = Watcher("linux", self.store, self.notifier, on_resolved=lambda a, n: self.resolved.append((a.key, n)))

    def job(self, label="sensitive-morning", dept=None):
        sched = Schedule("America/New_York", (CalendarEntry(9, 35, MON_FRI),))
        return Job(label, "systemd", sched, None, server_id="linux", department_id=dept)

    def tick(self, job, fires, now, dept_map=None, sensitive=()):
        status = jobs.job_status(job, fires, now)
        dept = department_for_job(dept_map, job.label) if dept_map else None
        cond = job_condition("linux", job, status, duplicate_runs=jobs.duplicate_runs(job, fires, now),
                             department_id=dept)
        snap = Snapshot("linux", [], [cond], None, sensitive)
        self.w.tick(snap, now.timestamp())
        return status

    def open_kinds(self):
        return sorted((a.kind, a.subject) for a in self.store.open_alerts())


class MissedLateFailed(Base):
    def test_missed_opens_at_expected_plus_grace_not_before(self):
        j = self.job()
        prev = ny(17, 9, 35)       # Thursday's run was fine; only Friday's is in question
        thu = fires_of(line_start("t", prev + timedelta(seconds=3), prev), line_end("t", prev + timedelta(minutes=1)))
        self.tick(j, thu, E + timedelta(minutes=9, seconds=59))
        self.assertEqual(self.open_kinds(), [])
        self.tick(j, thu, E + timedelta(minutes=10, seconds=1))
        self.assertEqual(self.open_kinds(), [("missed_job", "sensitive-morning")])
        self.assertEqual(self.store.open_alerts()[0].severity, "urgent")

    def test_non_sensitive_late_run_resolves_quietly_with_note(self):
        j = self.job()
        self.tick(j, [], E + timedelta(minutes=12))
        self.assertEqual(len(self.store.open_alerts()), 1)
        ran = fires_of(line_start("r1", E + timedelta(minutes=14)), line_end("r1", E + timedelta(minutes=15)))
        status = self.tick(j, ran, E + timedelta(minutes=16))
        self.assertEqual(status.status, "late")
        self.assertEqual(self.open_kinds(), [])
        a = self.store.recent(E.timestamp() + 3600)[0]
        self.assertEqual(a.resolution_note, "ran late")
        self.assertEqual(self.resolved, [(("linux", "missed_job", "sensitive-morning"), "ran late")])
        pushed_after = [p for p in self.notifier.sent]
        self.assertEqual(len(pushed_after), 0)   # alert never aged past the settle time; nothing pushed for the resolution

    def test_resolution_is_never_pushed(self):
        j = self.job()
        self.tick(j, [], E + timedelta(minutes=12))
        self.tick(j, [], E + timedelta(minutes=14))      # past settle: the missed push goes out
        n = len(self.notifier.sent)
        self.assertEqual(n, 1)
        ran = fires_of(line_start("r1", E + timedelta(minutes=15)), line_end("r1", E + timedelta(minutes=16)))
        self.tick(j, ran, E + timedelta(minutes=17))
        self.assertEqual(len(self.notifier.sent), n)

    def test_sensitive_late_past_grace_stays_urgent_even_though_it_ran(self):
        j = self.job()
        dm = {"sensitive-morning": SENSITIVE}
        ran = fires_of(line_start("r1", E + timedelta(minutes=14)), line_end("r1", E + timedelta(minutes=15)))
        status = self.tick(j, ran, E + timedelta(minutes=20), dm, sensitive=[SENSITIVE])
        self.assertEqual(status.status, "late")
        self.assertEqual(self.open_kinds(), [("missed_job", "sensitive-morning")])
        a = self.store.open_alerts()[0]
        self.assertEqual(a.severity, "urgent")
        self.assertEqual(a.department, SENSITIVE)
        self.assertIn("ran late", a.text)

    def test_sensitive_flag_comes_from_departments_jobs_for_a_timer_name(self):
        depts = parse_departments({"departments": [
            {"id": SENSITIVE, "name": "T", "folder": "agents/t", "server_id": "linux",
             "workspaces": ["t"], "sensitive": True, "jobs": ["sensitive-morning.timer"]}]})
        dm = job_department_map(depts)
        j = self.job(label="sensitive-morning.service")
        ran = fires_of(line_start("r1", E + timedelta(minutes=14)), line_end("r1", E + timedelta(minutes=15)))
        self.tick(j, ran, E + timedelta(minutes=20), dm, sensitive=[d.id for d in depts if d.sensitive])
        self.assertEqual(self.open_kinds(), [("missed_job", "sensitive-morning.service")])

    def test_non_sensitive_late_run_never_alerts(self):
        j = self.job()
        ran = fires_of(line_start("r1", E + timedelta(minutes=14)), line_end("r1", E + timedelta(minutes=15)))
        self.tick(j, ran, E + timedelta(minutes=20))
        self.assertEqual(self.open_kinds(), [])

    def test_failed_on_non_zero_exit(self):
        j = self.job()
        ran = fires_of(line_start("r1", E + timedelta(seconds=2)), line_end("r1", E + timedelta(minutes=1), code=3))
        self.tick(j, ran, E + timedelta(minutes=2))
        self.assertEqual(self.open_kinds(), [("job_failed", "sensitive-morning")])
        self.assertEqual(self.store.open_alerts()[0].severity, "urgent")

    def test_ok_run_has_no_alert(self):
        j = self.job()
        ran = fires_of(line_start("r1", E + timedelta(seconds=2)), line_end("r1", E + timedelta(minutes=1)))
        self.tick(j, ran, E + timedelta(minutes=30))
        self.assertEqual(self.open_kinds(), [])

    def test_failed_job_source_keeps_alerts_open(self):
        j = self.job()
        self.tick(j, [], E + timedelta(minutes=12))
        snap = Snapshot("linux", [], [], None, (), jobs_known=False)
        self.w.tick(snap, (E + timedelta(minutes=13)).timestamp())
        self.assertEqual(self.open_kinds(), [("missed_job", "sensitive-morning")])


class Duplicates(Base):
    def test_two_fire_records_for_one_expected_fire(self):
        j = self.job()
        two = fires_of(line_start("a", E + timedelta(seconds=1), E), line_end("a", E + timedelta(minutes=1)),
                       line_start("b", E + timedelta(minutes=2), E), line_end("b", E + timedelta(minutes=3)))
        self.assertEqual(jobs.duplicate_runs(j, two, E + timedelta(minutes=5)), 2)
        self.tick(j, two, E + timedelta(minutes=5))
        self.assertEqual(self.open_kinds(), [("duplicate", "job:sensitive-morning")])
        self.assertEqual(self.store.open_alerts()[0].severity, "urgent")

    def test_one_run_is_not_a_duplicate_and_next_fire_clears_it(self):
        j = self.job()
        one = fires_of(line_start("a", E + timedelta(seconds=1), E), line_end("a", E + timedelta(minutes=1)))
        self.assertEqual(jobs.duplicate_runs(j, one, E + timedelta(minutes=5)), 1)
        two = fires_of(line_start("a", E + timedelta(seconds=1), E), line_end("a", E + timedelta(minutes=1)),
                       line_start("b", E + timedelta(minutes=2), E), line_end("b", E + timedelta(minutes=3)))
        self.tick(j, two, E + timedelta(minutes=5))
        self.assertEqual(len(self.store.open_alerts()), 1)
        mon = ny(21, 9, 36)    # Monday's fire: the old pair no longer covers the latest fire
        self.tick(j, two, mon)
        self.assertEqual([a for a in self.store.open_alerts() if a.kind == "duplicate"], [])

    def test_skip_record_is_not_a_run(self):
        j = self.job()
        skip = json.dumps({"v": 1, "event": "skip", "at": (E + timedelta(minutes=1)).isoformat(),
                           "expected_at": E.isoformat(), "reason": "late"})
        f = fires_of(line_start("a", E + timedelta(seconds=1), E), line_end("a", E + timedelta(minutes=1)), skip)
        self.assertEqual(jobs.duplicate_runs(j, f, E + timedelta(minutes=5)), 1)

    def test_no_schedule_means_zero(self):
        j = Job("x", "session-cron", None, None)
        self.assertEqual(jobs.duplicate_runs(j, [], E), 0)


class SessionCrons(Base):
    def write(self, data):
        path = os.path.join(self.tmp.name, "session-crons.json")
        with open(path, "w") as f:
            json.dump(data, f)
        return path

    def test_missing_file_is_nothing(self):
        self.assertEqual(jobs.read_session_crons(os.path.join(self.tmp.name, "none.json")), ([], []))

    def test_reads_epoch_and_iso_and_skips_bad_entries(self):
        path = self.write([
            {"label": "intake-poll", "department": "coordinator", "created_at": 1000, "expires_at": 1000 + 7 * 86400},
            {"label": "iso", "department": None, "created_at": "2026-12-17T10:00:00+00:00",
             "expires_at": "2026-12-24T10:00:00+00:00"},
            {"label": "", "created_at": 1, "expires_at": 2},
            {"label": "naive", "created_at": "2026-12-17T10:00:00", "expires_at": 5},
            "junk"])
        crons, problems = jobs.read_session_crons(path)
        self.assertEqual([c.label for c in crons], ["intake-poll", "iso"])
        self.assertEqual(len(problems), 3)
        self.assertEqual(crons[1].expires_at, datetime(2026, 12, 24, 10, tzinfo=timezone.utc).timestamp())

    def test_corrupt_file_reports_a_problem_not_an_exception(self):
        path = os.path.join(self.tmp.name, "bad.json")
        with open(path, "w") as f:
            f.write("{nope")
        crons, problems = jobs.read_session_crons(path)
        self.assertEqual(crons, [])
        self.assertEqual(len(problems), 1)

    def cron_tick(self, expires, now):
        cron = jobs.SessionCron("intake-poll", "coordinator", 0.0, expires)
        self.w.tick(Snapshot("linux", [], [session_cron_condition("linux", cron)], None, ()), now)

    def test_expiring_alert_opens_24h_before_and_not_earlier(self):
        exp = 1_000_000.0
        self.cron_tick(exp, exp - 24 * 3600 - 1)
        self.assertEqual(self.open_kinds(), [])
        self.cron_tick(exp, exp - 24 * 3600)
        self.assertEqual(self.open_kinds(), [("cron_expiring", "intake-poll")])
        a = self.store.open_alerts()[0]
        self.assertEqual(a.severity, "normal")
        self.assertIn("24 h", a.text)

    def test_expiring_alert_resolves_after_expiry_or_renewal(self):
        exp = 1_000_000.0
        self.cron_tick(exp, exp - 3600)
        self.assertEqual(len(self.store.open_alerts()), 1)
        self.cron_tick(exp + 7 * 86400, exp - 1800)         # renewed
        self.assertEqual(self.store.open_alerts(), [])

    def test_cron_job_object_lists_expiry(self):
        c = jobs.SessionCron("x", "coordinator", 0.0, 86400.0)
        j = jobs.session_cron_job(c, "linux")
        self.assertEqual(j.kind, "session-cron")
        self.assertEqual(j.expires_at.timestamp(), 86400.0)


class DepartmentJobs(unittest.TestCase):
    def d(self, **kw):
        base = {"id": "a", "name": "A", "folder": "agents/a", "server_id": "linux", "workspaces": ["a"]}
        base.update(kw)
        return base

    def test_jobs_map_and_suffix_normalising(self):
        depts = parse_departments({"departments": [self.d(jobs=["com.x.job", "t.timer"])]})
        self.assertEqual(depts[0].jobs, ("com.x.job", "t.timer"))
        self.assertEqual(department_for_job(depts, "t.service"), "a")
        self.assertEqual(department_for_job(depts, "com.x.job"), "a")
        self.assertIsNone(department_for_job(depts, "other"))

    def test_default_is_empty_and_bad_values_refused(self):
        self.assertEqual(parse_departments({"departments": [self.d()]})[0].jobs, ())
        with self.assertRaises(DepartmentError):
            parse_departments({"departments": [self.d(jobs="x")]})
        with self.assertRaises(DepartmentError):
            parse_departments({"departments": [self.d(jobs=[""])]})

    def test_one_job_cannot_belong_to_two_departments(self):
        with self.assertRaises(DepartmentError):
            parse_departments({"departments": [self.d(jobs=["j.timer"]),
                                               self.d(id="b", workspaces=["b"], jobs=["j"])]})

    def test_example_file_still_loads(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "examples", "departments.example.json")) as f:
            depts = parse_departments(json.load(f))
        self.assertEqual(department_for_job(depts, "sensitive-close.timer"), "sensitive-team")


if __name__ == "__main__":
    unittest.main()
