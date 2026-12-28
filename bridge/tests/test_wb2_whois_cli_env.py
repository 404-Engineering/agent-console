import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
# WB2: TAILSCALE_BE_CLI=1 for the CLI whois (D1); check-config --probe-whois; ESRCH in
# proc_safety logged at DEBUG, not as a refusal.
#
# The "VPN CLI" is WB1's fake: a Python script in a temp dir that records its argv and its
# environment (from /proc) to a run file. No real VPN is run.
import io
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

from console_bridge import proc_safety
from console_bridge import whois as whois_mod
from console_bridge.cli import main, probe_whois
from console_bridge.whois import WhoisClient, WhoisError, cli_env
from tests.test_wb1_whois_backend import OWNER, SELF, FakeCLI, base_config
from tests.test_whois import whois_answer

EXPECTED_ENV = {"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"),
                "TAILSCALE_BE_CLI": "1"}
MAC = "nMAC1CNTRL"
LISTEN = "100.100.100.1"     # base_config's listen_host


class CliEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cli = FakeCLI(self.tmp.name)

    def test_cli_env_is_exactly_three_keys(self):
        self.assertEqual(cli_env(), EXPECTED_ENV)

    def test_nothing_from_the_parent_environment(self):
        noisy = {"TERM": "xterm-256color", "WB2_LEAK": "secret", "TAILSCALE_BE_CLI": "0",
                 "PATH": "/opt/evil/bin:/usr/bin"}
        with mock.patch.dict(os.environ, noisy):
            env = cli_env()
        self.assertEqual(env, EXPECTED_ENV)
        self.assertNotIn("TERM", env)

    def test_child_sees_exactly_the_three(self):
        self.cli.answer(whois_answer(stable=MAC, name="mac.example.ts.net."))
        with mock.patch.dict(os.environ, {"TERM": "xterm", "WB2_LEAK": "x"}):
            WhoisClient(backend="vpn_cli", cli_path=self.cli.path).lookup("100.64.0.9", 41000)
        run = self.cli.runs()[0]
        if run["env"] is None:
            self.skipTest("no /proc here: the child's environment can't be read")
        self.assertEqual(run["env"], EXPECTED_ENV)

    def test_docstring_gives_the_reason(self):
        doc = whois_mod.cli_env.__doc__
        self.assertIn("TAILSCALE_BE_CLI=1", doc)
        self.assertIn("GUI", doc)


class ProbeWhoisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cli = FakeCLI(self.tmp.name)

    def write_config(self, **over):
        path = os.path.join(self.tmp.name, "bridge.json")
        d = base_config(self.tmp.name, whois_backend="vpn_cli", vpn_cli=self.cli.path)
        d.update(over)
        with open(path, "w") as f:
            json.dump(d, f)
        return path

    def run_cli(self, argv, whois=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = main(argv, whois=whois, out=out)
        return code, out.getvalue(), err.getvalue()

    def probe_lines(self, out):
        return [line for line in out.splitlines() if line.startswith("whois probe:")]

    def test_without_the_flag_nothing_runs(self):
        self.cli.answer(whois_answer(stable=SELF, name="mac.example.ts.net."))
        code, out, err = self.run_cli(["--config", self.write_config(), "check-config"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cli.runs(), [])
        self.assertEqual(self.probe_lines(out), [])

    def test_ok_prints_only_the_node_name(self):
        self.cli.answer(whois_answer(stable=SELF, name="mac.example.ts.net."))
        code, out, err = self.run_cli(["check-config", "--probe-whois",
                                       "--config", self.write_config()])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.probe_lines(out), ["whois probe: ok (mac.example.ts.net)"])
        self.assertNotIn(OWNER, out)
        self.assertNotIn(SELF, out)
        self.assertNotIn("LoginName", out)
        runs = self.cli.runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["argv"][1:], ["whois", "--json", LISTEN])

    def test_not_json(self):
        self.cli.write("sys.stdout.write('VPN GUI banner, not an answer')")
        code, out, _ = self.run_cli(["--config", self.write_config(), "check-config",
                                     "--probe-whois"])
        self.assertEqual(code, 1)
        lines = self.probe_lines(out)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("whois probe: FAILED: "), lines[0])
        self.assertIn("not JSON", lines[0])
        self.assertNotIn("banner", lines[0])            # never the answer itself

    def test_timeout(self):
        self.cli.write("time.sleep(30)")
        client = WhoisClient(backend="vpn_cli", cli_path=self.cli.path, timeout=0.5)
        code, out, _ = self.run_cli(["--config", self.write_config(), "check-config",
                                     "--probe-whois"], whois=client)
        self.assertEqual(code, 1)
        lines = self.probe_lines(out)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("whois probe: FAILED: "), lines[0])
        self.assertIn("timed out", lines[0])

    def test_failure_reason_short_and_redacted(self):
        class Stub:
            def lookup(self, ip, port=None):
                raise WhoisError(f"vpn whois exited 1: {OWNER} {SELF}\x1b[31m " + "x" * 300)
        cfg = mock.Mock(listen_host=LISTEN, owner_login=OWNER, self_node=SELF)
        ok, line = probe_whois(cfg, Stub())
        self.assertFalse(ok)
        self.assertTrue(line.startswith("whois probe: FAILED: "))
        self.assertNotIn(OWNER, line)
        self.assertNotIn(SELF, line)
        self.assertNotIn("\x1b", line)
        self.assertLessEqual(len(line) - len("whois probe: FAILED: "), 120)

    def test_localapi_non_json_says_not_json(self):
        class Resp:
            status = 200

            def read(self, n):
                return b"<html>not an answer</html>"

        with mock.patch.object(whois_mod._UnixHTTPConnection, "request"), \
                mock.patch.object(whois_mod._UnixHTTPConnection, "getresponse",
                                  return_value=Resp()):
            with self.assertRaises(WhoisError) as cm:
                WhoisClient(socket_path="/nonexistent/wb2.sock").lookup(LISTEN)
        self.assertIn("not JSON", str(cm.exception))


class ProcessLookupTests(unittest.TestCase):
    """ESRCH from killpg: the group is already gone. DEBUG, False, not a refusal."""

    def start_child(self):
        proc = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                                stdin=subprocess.PIPE, start_new_session=True)

        def cleanup():
            proc.stdin.close()
            proc.wait(timeout=10)
        self.addCleanup(cleanup)
        return proc

    def test_esrch_is_debug_and_not_a_refusal(self):
        proc = self.start_child()
        before = list(proc_safety.refusals)
        with mock.patch.object(proc_safety.os, "killpg",
                               side_effect=ProcessLookupError(3, "No such process")) as kp, \
                self.assertLogs("console_bridge.proc_safety", level="DEBUG") as logs:
            self.assertFalse(proc_safety.kill_child_group(proc, signal.SIGKILL))
        kp.assert_called_once_with(proc.pid, signal.SIGKILL)
        self.assertEqual(proc_safety.refusals, before)
        self.assertTrue(logs.records)
        self.assertTrue(all(r.levelno == logging.DEBUG for r in logs.records), logs.output)
        self.assertIn("already gone", logs.output[0])

    def test_other_oserror_still_a_warning_refusal(self):
        proc = self.start_child()
        with mock.patch.object(proc_safety.os, "killpg",
                               side_effect=PermissionError(1, "Operation not permitted")), \
                self.assertLogs("console_bridge.proc_safety", level="DEBUG") as logs:
            self.assertFalse(proc_safety.kill_child_group(proc, signal.SIGKILL))
        self.assertIn("killpg failed (PermissionError)", proc_safety.refusals[-1])
        self.assertEqual([r.levelno for r in logs.records], [logging.WARNING])


if __name__ == "__main__":
    unittest.main()
