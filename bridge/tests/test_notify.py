import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from console_bridge.notify import (DryRunNotifier, SshPushNotifier, load_notify_config, make_notifier,
                                   DRY_RUN, SSH)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, obj, raw=None):
        p = os.path.join(self.tmp.name, "notify.json")
        with open(p, "w") as f:
            f.write(raw if raw is not None else json.dumps(obj))
        return p

    def test_missing_is_dry_run(self):
        c = load_notify_config(os.path.join(self.tmp.name, "none.json"))
        self.assertEqual(c.mode, DRY_RUN)
        self.assertIsNone(c.problem)

    def test_invalid_json_is_dry_run(self):
        c = load_notify_config(self.write(None, "{bad"))
        self.assertEqual(c.mode, DRY_RUN)
        self.assertIn("unreadable", c.problem)

    def test_not_object_and_unknown_keys_and_bad_mode(self):
        for obj in ([], {"mode": "ssh", "topic": "x"}, {"mode": "carrier-pigeon"}):
            c = load_notify_config(self.write(obj))
            self.assertEqual(c.mode, DRY_RUN, obj)
            self.assertIsNotNone(c.problem, obj)

    def test_ssh_needs_all_fields(self):
        full = {"mode": "ssh", "host": "tp", "key_path": "/k", "remote_command": "push-notify"}
        c = load_notify_config(self.write(full))
        self.assertEqual((c.mode, c.host, c.key_path, c.remote_command), (SSH, "tp", "/k", "push-notify"))
        for missing in ("host", "key_path", "remote_command"):
            d = dict(full)
            del d[missing]
            c = load_notify_config(self.write(d))
            self.assertEqual(c.mode, DRY_RUN, missing)
            self.assertIn(missing, c.problem)

    def test_host_cannot_look_like_an_option(self):
        c = load_notify_config(self.write({"mode": "ssh", "host": "-oProxyCommand=x", "key_path": "/k",
                                           "remote_command": "c"}))
        self.assertEqual(c.mode, DRY_RUN)

    def test_example_file_loads(self):
        here = os.path.dirname(os.path.abspath(__file__))
        c = load_notify_config(os.path.join(here, "..", "examples", "notify.example.json"))
        self.assertEqual(c.mode, DRY_RUN)
        self.assertIsNone(c.problem)

    def test_make_notifier(self):
        self.assertIsInstance(make_notifier(load_notify_config(os.path.join(self.tmp.name, "x"))), DryRunNotifier)
        c = load_notify_config(self.write({"mode": "ssh", "host": "tp", "key_path": "/k", "remote_command": "c"}))
        self.assertIsInstance(make_notifier(c, runner=lambda *a, **k: None), SshPushNotifier)


class DryRunTests(unittest.TestCase):
    def test_appends_json_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "out", "dry.jsonl")
            n = DryRunNotifier(p)
            self.assertTrue(n.send("linux", "Session gone", "urgent", "linux: x", 5.0))
            self.assertTrue(n.send("linux", "T2", "default", "y", 6.0))
            with open(p) as f:
                lines = [json.loads(l) for l in f]
            self.assertEqual(lines[0], {"at": 5.0, "server": "linux", "title": "Session gone",
                                        "priority": "urgent", "text": "linux: x"})
            self.assertEqual(len(lines), 2)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_unwritable_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = os.path.join(d, "file")
            open(blocker, "w").close()
            self.assertFalse(DryRunNotifier(os.path.join(blocker, "x.jsonl")).send("a", "b", "default", "c"))


class SshTests(unittest.TestCase):
    def make(self, returncode=0, raises=None):
        calls = []

        def runner(argv, **kw):
            calls.append((argv, kw))
            if raises:
                raise raises
            return SimpleNamespace(returncode=returncode)
        return SshPushNotifier("tp.example", "~/.ssh/k", "push-notify", runner=runner), calls

    def test_argv(self):
        n, calls = self.make()
        text = "linux: it's gone; $(rm -rf x)"
        self.assertTrue(n.send("linux", "Session gone", "urgent", text))
        argv, kw = calls[0]
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[argv.index("-i") + 1], os.path.expanduser("~/.ssh/k"))
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(argv[-2], "tp.example")
        remote = shlex.split(argv[-1])
        self.assertEqual(remote, ["push-notify", "--title", "Session gone", "--priority", "urgent",
                                  "--server", "linux", "--", text])
        self.assertNotIn("shell", kw)
        self.assertIn("timeout", kw)

    def test_failure_paths(self):
        n, _ = self.make(returncode=255)
        self.assertFalse(n.send("linux", "t", "default", "x"))
        n, _ = self.make(raises=subprocess.TimeoutExpired("ssh", 1))
        self.assertFalse(n.send("linux", "t", "default", "x"))
        n, _ = self.make(raises=FileNotFoundError())
        self.assertFalse(n.send("linux", "t", "default", "x"))


if __name__ == "__main__":
    unittest.main()
