"""LJ2: launchd `runs` increase as evidence of a fire (D2) and the label filter (D3).
A fake runner and a fake clock stand in for launchctl and time; nothing real is run."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import plistlib
import shutil
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from console_bridge import app as app_mod
from console_bridge.config import ConfigError, parse_config
from console_bridge.readers import departments as dept_mod
from console_bridge.readers import jobs as jobs_mod
from console_bridge.readers import launchd

from tests.test_server import make_config

UTC = timezone.utc
TZ = "America/New_York"
# Monday 2026-12-21: the job fires daily at 09:35 EST = 14:35 UTC.
E_UTC = datetime(2026, 12, 21, 14, 35, tzinfo=UTC)
LABEL = "com.example.morning"


def at(minutes, seconds=0):
    """A UTC time `minutes` after the 09:35 fire."""
    return E_UTC + timedelta(minutes=minutes, seconds=seconds)


def print_text(runs, code=0, state="not running"):
    return ("gui/501/%s = {\n\tstate = %s\n\truns = %d\n\tlast exit code = %s\n}\n"
            % (LABEL, state, runs, "(never exited)" if code is None else code))


class Runner:
    def __init__(self, runs=0, code=0, state="not running"):
        self.runs, self.code, self.state = runs, code, state
        self.calls = []

    def __call__(self, uid, label):
        self.calls.append(label)
        return print_text(self.runs, self.code, self.state)


def plist(label, hour=9, minute=35):
    return plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/echo"],
                           "StartCalendarInterval": {"Hour": hour, "Minute": minute}})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lj2-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.agents = os.path.join(self.dir, "agents")
        os.makedirs(self.agents)
        self.state = os.path.join(self.dir, "state", "launchd-runs.json")

    def write(self, label, **kw):
        with open(os.path.join(self.agents, label + ".plist"), "wb") as f:
            f.write(plist(label, **kw))

    def poll(self, now, runner, **kw):
        return app_mod.launchd_jobs(TZ, self.agents, uid=501, runner=runner, state_path=self.state,
                                    now_fn=lambda: now, **kw)

    def status(self, jobs, now, label=LABEL):
        job = next(j for j in jobs if j.label == label)
        return jobs_mod.job_status(job, [], now)


class RunsEvidence(Base):
    def setUp(self):
        super().setUp()
        self.write(LABEL)

    def test_increase_around_fire_is_ok_and_missed_clears(self):
        r = Runner(runs=3)
        self.poll(at(-30), r)                                 # first poll: stores 3, infers nothing
        jobs, _ = self.poll(at(12), r)                        # past E + grace: still 3
        self.assertEqual(self.status(jobs, at(12)).status, "missed")
        r.runs = 4                                            # it ran (late); seen at the next poll
        jobs, _ = self.poll(at(12, 30), r)
        st = self.status(jobs, at(12, 30))
        self.assertNotEqual(st.status, "missed")
        self.assertEqual(st.status, "late")                   # observed after E + grace + slack?
        jobs, _ = self.poll(at(13), r)
        self.assertNotEqual(self.status(jobs, at(13)).status, "missed")

    def test_increase_within_grace_is_ok(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        r.runs = 4
        jobs, _ = self.poll(at(1), r)
        st = self.status(jobs, at(1))
        self.assertEqual(st.status, "ok")
        self.assertEqual(self.status(jobs, at(60)).status, "ok")   # stays ok after the grace

    def test_observation_inside_one_poll_interval_after_grace_is_ok(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        r.runs = 4
        jobs, _ = self.poll(at(10, 20), r)                    # 20 s after E + grace: within 30 s slack
        self.assertEqual(self.status(jobs, at(11)).status, "ok")
        r2 = Runner(runs=5)
        self.poll(at(24 * 60 - 5), r2)
        r2.runs = 6
        jobs, _ = self.poll(at(24 * 60 + 10, 40), r2)         # 40 s late: beyond the slack
        self.assertEqual(self.status(jobs, at(24 * 60 + 11)).status, "late")

    def test_no_change_after_grace_is_missed(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        jobs, _ = self.poll(at(11), r)
        self.assertEqual(self.status(jobs, at(11)).status, "missed")

    def test_first_poll_infers_nothing(self):
        jobs, _ = self.poll(at(11), Runner(runs=7))
        self.assertEqual(self.status(jobs, at(11)).status, "missed")
        self.assertEqual(jobs[0].evidence.observations, ())
        with open(self.state) as f:
            self.assertEqual(json.load(f)[LABEL]["runs"], 7)

    def test_decrease_resets_silently(self):
        r = Runner(runs=9)
        self.poll(at(-5), r)
        r.runs = 2                                            # launchd restarted
        jobs, _ = self.poll(at(11), r)
        self.assertEqual(jobs[0].evidence.observations, ())
        self.assertEqual(self.status(jobs, at(11)).status, "missed")
        with open(self.state) as f:
            self.assertEqual(json.load(f)[LABEL]["runs"], 2)
        r.runs = 3                                            # and counts again from there
        jobs, _ = self.poll(at(12), r)
        self.assertEqual(len(jobs[0].evidence.observations), 1)

    def test_nonzero_exit_code_is_failed(self):
        r = Runner(runs=3, code=0)
        self.poll(at(-5), r)
        r.runs, r.code = 4, 1
        jobs, _ = self.poll(at(1), r)
        st = self.status(jobs, at(1))
        self.assertEqual(st.status, "failed")
        self.assertIn("1", st.detail)

    def test_running_job_has_no_exit_code_and_is_ok(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        r.runs, r.state, r.code = 4, "running", None
        jobs, _ = self.poll(at(1), r)
        self.assertIsNone(jobs[0].evidence.observations[0][1])
        self.assertIn(self.status(jobs, at(1)).status, ("ok", "running"))

    def test_fire_records_win(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        r.runs, r.code = 4, 1                                 # observation would say failed
        jobs, _ = self.poll(at(1), r)
        rec = jobs_mod.Fire("x", at(0), at(0, 5), at(0, 9), 0)
        st = jobs_mod.job_status(jobs[0], [rec], at(1))
        self.assertEqual(st.status, "ok")

    def test_state_file_is_0600_and_format(self):
        r = Runner(runs=3)
        self.poll(at(-5), r)
        r.runs = 4
        self.poll(at(1), r)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o600)
        with open(self.state) as f:
            ent = json.load(f)[LABEL]
        self.assertEqual(ent["runs"], 4)
        datetime.fromisoformat(ent["seen_at"])
        self.assertEqual(ent["observations"][0]["source"], "launchd-runs")
        self.assertEqual(ent["observations"][0]["exit_code"], 0)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.state))], ["launchd-runs.json"])

    def test_at_most_20_observations(self):
        r = Runner(runs=0)
        self.poll(at(0), r)
        for i in range(1, 26):
            r.runs = i
            self.poll(at(i), r)
        with open(self.state) as f:
            self.assertEqual(len(json.load(f)[LABEL]["observations"]), 20)

    def test_corrupt_state_is_ignored_with_a_note(self):
        os.makedirs(os.path.dirname(self.state))
        with open(self.state, "w") as f:
            f.write("{not json")
        jobs, problem = self.poll(at(11), Runner(runs=3))
        self.assertIn("corrupt", problem)
        self.assertEqual(self.status(jobs, at(11)).status, "missed")
        with open(self.state) as f:                           # replaced by a good file
            self.assertEqual(json.load(f)[LABEL]["runs"], 3)
        for bad in ('[1]', '{"x": {"runs": "a", "seen_at": "2026-01-01T00:00:00+00:00"}}',
                    '{"x": {"runs": 1, "seen_at": "2026-01-01T00:00:00"}}'):
            with open(self.state, "w") as f:
                f.write(bad)
            self.assertIsNotNone(launchd.load_runs_state(self.state)[1])

    def test_no_state_path_means_no_state_file(self):
        jobs, _ = app_mod.launchd_jobs(TZ, self.agents, uid=501, runner=Runner(runs=3))
        self.assertFalse(os.path.exists(self.state))
        self.assertEqual(jobs[0].evidence.observations, ())

    def test_removed_label_is_forgotten(self):
        self.poll(at(0), Runner(runs=3))
        os.unlink(os.path.join(self.agents, LABEL + ".plist"))
        self.write("com.example.other")
        self.poll(at(1), Runner(runs=1))
        with open(self.state) as f:
            self.assertEqual(list(json.load(f)), ["com.example.other"])


class LabelFilter(Base):
    LABELS = ("com.example.a", "com.example.b", "com.apple.thing", "org.vendor.updater")

    def setUp(self):
        super().setUp()
        for label in self.LABELS:
            self.write(label)
        self.runner = Runner(runs=1)

    def listed(self, **kw):
        self.runner.calls.clear()
        jobs, problem = self.poll(at(0), self.runner, **kw)
        return sorted(j.label for j in jobs), problem

    def dmap(self, *job_names):
        d = dept_mod.Department if hasattr(dept_mod, "Department") else None
        self.assertIsNotNone(d)
        return {dept_mod.normalize_job_name(n): "sensitive" for n in job_names}

    def test_default_without_departments_lists_everything(self):
        got, problem = self.listed()
        self.assertEqual(got, sorted(self.LABELS))
        self.assertIsNone(problem)

    def test_default_with_departments_lists_only_their_labels(self):
        got, problem = self.listed(dept_map=self.dmap("com.apple.thing"))
        self.assertEqual(got, ["com.apple.thing"])
        self.assertEqual(sorted(self.runner.calls), ["com.apple.thing"])   # others never run
        self.assertIn("3 plist(s) not listed", problem)
        for label in self.LABELS:
            self.assertNotIn(label, problem)

    def test_prefixes(self):
        got, problem = self.listed(label_prefixes=("com.example.",))
        self.assertEqual(got, ["com.example.a", "com.example.b"])
        self.assertEqual(sorted(self.runner.calls), ["com.example.a", "com.example.b"])
        self.assertIn("2 plist(s) not listed", problem)

    def test_department_labels_always_listed_with_prefixes(self):
        got, _ = self.listed(label_prefixes=("com.example.a",), dept_map=self.dmap("org.vendor.updater"))
        self.assertEqual(got, ["com.example.a", "org.vendor.updater"])

    def test_filtered_labels_not_in_runs_state(self):
        self.listed(label_prefixes=("com.example.",))
        with open(self.state) as f:
            self.assertEqual(sorted(json.load(f)), ["com.example.a", "com.example.b"])

    def test_config_key(self):
        base = make_config_dict()
        self.assertEqual(parse_config(base).launchd_label_prefixes, ())
        base["launchd_label_prefixes"] = ["com.example.", "com.example."]
        self.assertEqual(parse_config(base).launchd_label_prefixes, ("com.example.",))
        for bad in ("com.x", [""], [1], ["a b"], [["x"]], ["x"] * 65):
            base["launchd_label_prefixes"] = bad
            with self.assertRaises(ConfigError):
                parse_config(base)


def make_config_dict():
    d = {"server_id": "linux", "listen_host": "100.100.100.60", "listen_port": 8765,
         "owner_login": "user@example.com", "self_node": "nEXAMPLE1CNTRL"}
    return d


if __name__ == "__main__":
    unittest.main()
