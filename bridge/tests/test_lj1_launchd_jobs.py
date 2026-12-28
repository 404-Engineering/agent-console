"""LJ1: launchd job source (read-only `launchctl print`). The Linux server has no launchd: a fake runner
stands in, and the real runner is only checked through a fake `subprocess.run`."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from console_bridge import app as app_mod
from console_bridge import cli
from console_bridge.config import ConfigError, parse_config
from console_bridge.devices import save_devices
from console_bridge.readers import launchd

from tests.test_app_integration import AppCase
from tests.test_server import make_config

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "readers")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fixture(name):
    with open(os.path.join(FIX, name), "r") as f:
        return f.read()


def plist(label, **extra):
    d = {"Label": label, "ProgramArguments": ["/bin/echo", "hi"]}
    d.update(extra)
    return plistlib.dumps(d)


CAL = {"StartCalendarInterval": {"Hour": 9, "Minute": 35, "Weekday": 1}}


class FakeRunner:
    def __init__(self, table=None):
        self.table = table or {}
        self.calls = []

    def __call__(self, uid, label):
        self.calls.append((uid, label))
        v = self.table.get(label, fixture("launchctl-print-morning.txt"))
        if isinstance(v, Exception):
            raise v
        return v


def make_dir(testcase):
    d = tempfile.mkdtemp(prefix="lj1-")
    testcase.addCleanup(shutil.rmtree, d, ignore_errors=True)
    return d


def write(d, name, data):
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


class ListingTests(unittest.TestCase):
    def setUp(self):
        self.d = make_dir(self)
        write(self.d, "a.plist", plist("com.example.cal", **CAL))
        write(self.d, "b.plist", plist("com.example.interval", StartInterval=300))
        write(self.d, "bad.plist", b"this is <not> a plist with secret-token-123")
        write(self.d, ".hidden.plist", plist("com.example.hidden"))
        write(self.d, "big.plist", plist("com.example.big", Pad="x" * (300 * 1024)))
        write(self.d, "badlabel.plist", plist("bad label; rm -rf"))
        write(self.d, "notes.txt", b"ignore")
        write(self.d, "target.plist.real", plist("com.example.link"))
        os.symlink(os.path.join(self.d, "target.plist.real"), os.path.join(self.d, "link.plist"))
        os.mkdir(os.path.join(self.d, "sub.plist"))
        self.runner = FakeRunner()

    def run_it(self):
        return app_mod.launchd_jobs("America/New_York", self.d, uid=501, runner=self.runner)

    def test_only_good_plists_become_jobs(self):
        jobs, problem = self.run_it()
        self.assertEqual([j.label for j in jobs], ["com.example.cal", "com.example.interval"])
        self.assertTrue(all(j.kind == "launchd" for j in jobs))
        self.assertEqual(jobs[0].schedule.describe(), "09:35 Mon New York")
        self.assertIsNone(jobs[1].schedule)
        self.assertIsNotNone(jobs[0].next_expected_at)

    def test_problem_counts_without_contents(self):
        _, problem = self.run_it()
        self.assertIn("unreadable or invalid", problem)
        self.assertNotIn("secret-token", problem)
        self.assertNotIn("bad label", problem)
        self.assertIn("skipped", problem)

    def test_label_checked_before_argv(self):
        self.run_it()
        self.assertEqual(sorted(c[1] for c in self.runner.calls),
                         ["com.example.cal", "com.example.interval"])
        self.assertTrue(all(c[0] == 501 for c in self.runner.calls))

    def test_evidence_attached(self):
        jobs, _ = self.run_it()
        self.assertEqual(jobs[0].evidence.runs, 1)
        self.assertEqual(jobs[0].evidence.last_exit_code, 0)

    def test_not_loaded_gives_none_evidence(self):
        self.runner.table["com.example.cal"] = None
        jobs, _ = self.run_it()
        self.assertIsNone(jobs[0].evidence)
        self.assertIsNotNone(jobs[1].evidence)

    def test_timeout_and_garbage_do_not_fail_the_list(self):
        self.runner.table["com.example.cal"] = subprocess.TimeoutExpired(["launchctl"], 5)
        self.runner.table["com.example.interval"] = "nonsense"
        jobs, _ = self.run_it()
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(j.evidence is None for j in jobs))

    def test_missing_folder(self):
        jobs, problem = app_mod.launchd_jobs("America/New_York", os.path.join(self.d, "nope"),
                                             uid=1, runner=self.runner)
        self.assertEqual(jobs, [])
        self.assertIn("unreadable", problem)

    def test_at_most_200_files(self):
        d = make_dir(self)
        for i in range(205):
            write(d, "f%03d.plist" % i, plist("com.example.j%03d" % i))
        jobs, problem = app_mod.launchd_jobs("UTC", d, uid=1, runner=FakeRunner())
        self.assertEqual(len(jobs), 200)
        self.assertEqual(jobs[0].label, "com.example.j000")
        self.assertIn("5 plist files beyond", problem)

    def test_timezone_is_configurable(self):
        jobs, _ = app_mod.launchd_jobs("Europe/London", self.d, uid=1, runner=self.runner)
        self.assertEqual(jobs[0].schedule.describe(), "09:35 Mon London")
        default = launchd.parse_plist(plist("x", **CAL))
        self.assertEqual(default.schedule.tz, "America/New_York")


class ArgvTests(unittest.TestCase):
    def test_exact_argv_and_run_options(self):
        seen = {}

        def fake_run(argv, **kw):
            seen.update(argv=argv, kw=kw)
            return types.SimpleNamespace(returncode=0, stdout=b"x" * (300 * 1024))

        with mock.patch.object(subprocess, "run", fake_run):
            text = launchd.run_launchctl_print(501, "com.example.cal")
        self.assertEqual(seen["argv"], ["launchctl", "print", "gui/501/com.example.cal"])
        self.assertEqual(seen["kw"]["timeout"], 5)
        self.assertIs(seen["kw"]["stdin"], subprocess.DEVNULL)
        self.assertNotIn("shell", seen["kw"])
        self.assertEqual(len(text), 256 * 1024)

    def test_nonzero_exit_is_none(self):
        with mock.patch.object(subprocess, "run", lambda *a, **k: types.SimpleNamespace(
                returncode=113, stdout=b"")):
            self.assertIsNone(launchd.run_launchctl_print(501, "com.example.cal"))

    def test_bad_label_refused(self):
        for bad in ("", "-x", "a b", "a/b", "a;b", "x" * 129):
            with self.assertRaises(launchd.LaunchdError):
                launchd.print_argv(501, bad)

    def test_no_mutating_launchctl_verbs(self):
        verbs = ("load", "unload", "bootstrap", "bootout", "kickstart", "enable", "disable",
                 "start", "stop", "submit", "remove", "kill")
        for rel in ("console_bridge/readers/launchd.py", "console_bridge/app.py"):
            with open(os.path.join(HERE, rel)) as f:
                src = f.read()
            for v in verbs:
                bad = re.search(r"launchctl[\"']?\s*,?\s*[\"']?%s\b" % v, src)
                self.assertIsNone(bad, "%s: launchctl %s" % (rel, v))
            # the only launchctl argv in the code is the read-only print
            for m in re.finditer(r"\[\s*[\"']launchctl[\"']\s*,\s*[\"'](\w+)[\"']", src):
                self.assertEqual(m.group(1), "print")


class CommandMaskingTests(unittest.TestCase):
    def test_secret_argument_masked(self):
        d = make_dir(self)
        write(d, "a.plist", plistlib.dumps({"Label": "com.example.s", "ProgramArguments": [
            "/bin/tool", "--token", "ghp_abcdefghijklmnop12345", "ok"]}))
        jobs, _ = app_mod.launchd_jobs("UTC", d, uid=1, runner=FakeRunner())
        self.assertNotIn("ghp_abcdefghijklmnop12345", " ".join(jobs[0].command))
        self.assertIn("[hidden]", jobs[0].command)
        self.assertEqual(jobs[0].command[0], "/bin/tool")


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        c = make_config("/tmp/x")
        self.assertEqual(c.jobs_source, "systemd")
        self.assertEqual(c.launchd_agents_dir, os.path.expanduser("~/Library/LaunchAgents"))

    def test_launchd(self):
        c = make_config("/tmp/x", jobs_source="launchd", launchd_agents_dir="/tmp/agents")
        self.assertEqual((c.jobs_source, c.launchd_agents_dir), ("launchd", "/tmp/agents"))

    def test_errors(self):
        for over in ({"jobs_source": "cron"}, {"jobs_source": 1}, {"jobs_source": None},
                     {"launchd_agents_dir": "relative/dir"}, {"launchd_agents_dir": ""},
                     {"launchd_agents_dir": 5}):
            with self.assertRaises(ConfigError, msg=str(over)):
                make_config("/tmp/x", **over)

    def test_check_config_line(self):
        for src, want in (("systemd", "jobs source: systemd"),
                          ("launchd", "jobs source: launchd (/tmp/agents)")):
            out = io.StringIO()
            with tempfile.TemporaryDirectory() as t:
                c = make_config(t, jobs_source=src, launchd_agents_dir="/tmp/agents")
                save_devices(c.devices_path, [], c.self_node)
                cli.cmd_check_config(c, out)
            self.assertIn(want, out.getvalue())

    def test_example_config(self):
        with open(os.path.join(HERE, "examples", "bridge.example.json")) as f:
            self.assertEqual(json.load(f)["jobs_source"], "systemd")


class WiringAndHttpTests(AppCase):
    """GET /v1/jobs over loopback, wired from config `jobs_source: launchd`, fake runner."""

    def setUp(self):
        super().setUp()
        d = make_dir(self)
        write(d, "a.plist", plist("com.example.cal", **CAL))
        write(d, "b.plist", plist("com.example.interval", StartInterval=300))
        self.runner = FakeRunner()
        cfg = make_config(self.tmp, jobs_source="launchd", launchd_agents_dir=d)
        rt2 = app_mod.Runtime(cfg, whois=self.whois, stream=False)
        with mock.patch.object(launchd, "run_launchctl_print", self.runner):
            source = rt2._jobs_source
            self.rt._jobs_source = source
            self.rt._cache.clear()
            self.result = self.get("/v1/jobs")

    def test_jobs_shown(self):
        status, body = self.result
        self.assertEqual(status, 200)
        labels = {j["label"]: j for j in body["jobs"]}
        self.assertEqual(set(labels), {"com.example.cal", "com.example.interval"})
        self.assertEqual(labels["com.example.cal"]["kind"], "launchd")
        self.assertEqual(labels["com.example.cal"]["schedule"], "09:35 Mon New York")
        self.assertNotIn("command", labels["com.example.cal"])
        self.assertEqual(len(self.runner.calls), 2)

    def test_default_source_is_systemd(self):
        rt = app_mod.Runtime(self.config, whois=self.whois, stream=False)
        with mock.patch.object(app_mod, "systemd_jobs", lambda tz: ([], "sd")):
            self.assertEqual(rt._jobs_source(), ([], "sd"))


if __name__ == "__main__":
    unittest.main()
