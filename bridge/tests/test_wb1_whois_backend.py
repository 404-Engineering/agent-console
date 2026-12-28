import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
# WB1 (decision 14.33): whois_backend localapi | vpn_cli.
#
# No real VPN and no /Applications path: the "CLI" is a small Python script written to a
# temp dir, made executable and given as `vpn_cli`. It appends one JSON line per run to a
# run file (argv, its original environment from /proc, its pid, what stdin held).
import ast
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

from console_bridge import whois as whois_mod
from console_bridge.cli import main
from console_bridge.config import Config, ConfigError, parse_config
from console_bridge.devices import Device, load_devices, save_devices
from console_bridge.server import BridgeApp, make_server
from console_bridge.whois import (DEFAULT_SOCKET, DEFAULT_VPN_CLI, MAX_RESPONSE, Identity,
                                  WhoisClient, WhoisError, client_from_config, parse_whois)
from tests.test_whois import whois_answer

OWNER = "user@example.com"
SELF = "nSELF1CNTRL"
PEER = "nPEER1CNTRL"
MAC = "nMAC1CNTRL"
IP, PORT = "100.64.0.9", 41000
WHOIS_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "console_bridge", "whois.py")

_SCRIPT = """#!{python} -I
import json, os, sys, time
def _env():
    try:
        with open("/proc/self/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return None
    return dict(x.decode().split("=", 1) for x in raw.split(b"\\0") if x)
with open({runs!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv, "env": _env(), "pid": os.getpid(),
                         "stdin": sys.stdin.read() if sys.stdin else None}}) + "\\n")
{body}
"""


def base_config(tmp, **over):
    d = {"server_id": "linux", "listen_host": "100.100.100.1", "listen_port": 8765,
         "owner_login": OWNER, "self_node": SELF, "peer_nodes": [PEER],
         "devices_path": os.path.join(tmp, "devices.json"),
         "audit_dir": os.path.join(tmp, "audit")}
    d.update(over)
    return d


class FakeCLI:
    def __init__(self, tmp):
        self.dir = tmp
        self.path = os.path.join(tmp, "VPN")
        self.runs_path = os.path.join(tmp, "runs.jsonl")

    def write(self, body):
        with open(self.path, "w") as f:
            f.write(_SCRIPT.format(python=sys.executable, runs=self.runs_path, body=body))
        os.chmod(self.path, stat.S_IRWXU)
        return self.path

    def answer(self, data, rc=0, stderr=""):
        return self.write(f"sys.stdout.write({json.dumps(data)!r})\n"
                          f"sys.stderr.write({stderr!r})\n"
                          f"sys.exit({rc})")

    def runs(self):
        if not os.path.exists(self.runs_path):
            return []
        with open(self.runs_path) as f:
            return [json.loads(line) for line in f]


def gone(pid, wait=3.0):
    """True once `pid` no longer exists (or is only a zombie), checked from /proc."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                state = f.read().rsplit(b")", 1)[1].split()[0]
            if state in (b"Z", b"X"):
                return True
        except OSError:
            return True
        time.sleep(0.02)
    return False


class CLIBackendTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cli = FakeCLI(self.tmp.name)
        self.popens = []
        real = subprocess.Popen

        def recording_popen(*a, **kw):
            p = real(*a, **kw)
            self.popens.append((a, kw, p))
            return p
        patcher = mock.patch.object(whois_mod.subprocess, "Popen", side_effect=recording_popen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, timeout=2.0):
        return WhoisClient(backend="vpn_cli", cli_path=self.cli.path, timeout=timeout)


class GoodAnswerTests(CLIBackendTestCase):
    def test_identity_and_cache(self):
        self.cli.answer(whois_answer(stable=MAC, name="mac.example.ts.net."))
        c = self.client()
        ident = c.lookup(IP, PORT)
        self.assertEqual(ident, Identity(OWNER, MAC, "mac.example.ts.net", ()))
        self.assertEqual(c.lookup(IP, PORT), ident)
        self.assertEqual(c.lookup(IP, PORT + 1), ident)      # keyed by IP, like localapi
        self.assertEqual(len(self.cli.runs()), 1)             # the 2nd and 3rd were cached
        c.clear_cache()
        c.lookup(IP, PORT)
        self.assertEqual(len(self.cli.runs()), 2)

    def test_exact_argv_env_and_no_stdin(self):
        self.cli.answer(whois_answer(stable=MAC))
        self.client().lookup(IP, PORT)
        args, kw, proc = self.popens[0]
        self.assertEqual(args[0], [self.cli.path, "whois", "--json", "100.64.0.9:41000"])
        self.assertIs(kw.get("shell"), False)
        self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
        self.assertTrue(kw.get("start_new_session"))
        self.assertEqual(kw.get("env"), {"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"),
                                         "TAILSCALE_BE_CLI": "1"})   # WB2 (D1)
        self.assertIsNotNone(proc.returncode)                 # reaped
        run = self.cli.runs()[0]
        self.assertEqual(run["argv"], [self.cli.path, "whois", "--json", "100.64.0.9:41000"])
        self.assertEqual(run["stdin"], "")
        if run["env"] is not None:
            self.assertEqual(run["env"], {"PATH": "/usr/bin:/bin",
                                          "HOME": os.path.expanduser("~"),
                                          "TAILSCALE_BE_CLI": "1"})   # WB2 (D1): exactly three

    def test_ipv6_addr_format(self):
        self.cli.answer(whois_answer(stable=MAC))
        self.client().lookup("fd7a:115c:a1e0::9", 41000)
        self.assertEqual(self.cli.runs()[0]["argv"][1:],
                         ["whois", "--json", "[fd7a:115c:a1e0::9]:41000"])

    def test_bad_address_never_runs(self):
        self.cli.answer(whois_answer(stable=MAC))
        for ip, port in (("100.64.0.9; rm -rf ~", 1), ("--help", 1), (IP, 70000),
                         (IP, "1 2"), ("", None)):
            with self.assertRaises(WhoisError):
                self.client().lookup(ip, port)
        self.assertEqual(self.cli.runs(), [])

    def test_tagged_and_other_user_parse_like_localapi(self):
        for data in (whois_answer(login="tagged-devices", stable="nTP1CNTRL", tags=["tag:monitor"]),
                     whois_answer(login="other@example.org", stable="nOTH1CNTRL")):
            self.cli.answer(data)
            got = self.client().lookup(IP, PORT)
            self.assertEqual(got, parse_whois(data))


class FailClosedTests(CLIBackendTestCase):
    def assertFails(self, timeout=2.0, contains=None):
        c = self.client(timeout=timeout)
        with self.assertRaises(WhoisError) as cm:
            c.lookup(IP, PORT)
        self.assertLessEqual(len(str(cm.exception)), 200)
        if contains:
            self.assertIn(contains, str(cm.exception))
        for _, _, proc in self.popens:
            self.assertIsNotNone(proc.poll())                 # never left running
        return c, cm.exception

    def test_nonzero_exit(self):
        self.cli.answer(whois_answer(stable=MAC), rc=1, stderr="no such peer\n" + "x" * 5000)
        c, e = self.assertFails(contains="exited 1")
        self.assertIn("no such peer", str(e))
        # Failures are not cached: the next lookup runs the CLI again.
        with self.assertRaises(WhoisError):
            c.lookup(IP, PORT)
        self.assertEqual(len(self.cli.runs()), 2)

    def test_junk_output(self):
        self.cli.write("sys.stdout.write('not json at all')")
        self.assertFails(contains="not JSON")

    def test_empty_output(self):
        self.cli.write("pass")
        self.assertFails()

    def test_missing_fields(self):
        self.cli.answer({"Node": {"StableID": MAC}, "UserProfile": {}})
        self.assertFails(contains="lacks")

    def test_oversized_output(self):
        self.cli.write(f"sys.stdout.write(' ' * {MAX_RESPONSE + 10})\nsys.stdout.write('{{}}')")
        self.assertFails(contains="too large")

    def test_timeout_child_is_gone(self):
        self.cli.write("sys.stdout.write('{')\nsys.stdout.flush()\ntime.sleep(30)")
        t0 = time.monotonic()
        self.assertFails(timeout=0.5, contains="timed out")
        self.assertLess(time.monotonic() - t0, 5)
        pid = self.cli.runs()[0]["pid"]
        self.assertTrue(gone(pid))

    def test_grandchild_holding_the_pipe_is_stopped(self):
        self.cli.write(
            "import subprocess\n"
            "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({self.cli.runs_path + '.g'!r}, 'w').write(str(g.pid))\n"
            f"sys.stdout.write({json.dumps(whois_answer(stable=MAC))!r})\n"
            "sys.exit(0)")
        self.assertFails(timeout=0.8, contains="timed out")
        with open(self.cli.runs_path + ".g") as f:
            self.assertTrue(gone(int(f.read())))

    def test_missing_binary(self):
        c = WhoisClient(backend="vpn_cli", cli_path=os.path.join(self.tmp.name, "nope"))
        with self.assertRaises(WhoisError):
            c.lookup(IP, PORT)

    def test_not_executable(self):
        self.cli.answer(whois_answer(stable=MAC))
        os.chmod(self.cli.path, stat.S_IRUSR | stat.S_IWUSR)
        self.assertFails()


class HTTPRefusalTests(CLIBackendTestCase):
    """The server builds its whois client from config; a CLI failure refuses the request."""

    def start(self):
        cfg = parse_config(base_config(self.tmp.name, whois_backend="vpn_cli",
                                       vpn_cli=self.cli.path))
        save_devices(cfg.devices_path, [Device("Mac", MAC)], SELF)
        app = BridgeApp(cfg)
        self.assertEqual(app.whois.backend, "vpn_cli")
        srv = make_server(app, host="127.0.0.1", port=0, allow_loopback_for_tests=True)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def get(self, path="/v1/whoami"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read() or b"null")
        finally:
            conn.close()

    def test_good_answer_allowed(self):
        self.cli.answer(whois_answer(stable=MAC))
        self.start()
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body["node"], MAC)
        self.assertEqual(self.cli.runs()[0]["argv"][1:3], ["whois", "--json"])

    def test_failures_refused(self):
        self.start()
        for body in ("sys.exit(1)", "sys.stdout.write('junk')", "pass",
                     f"sys.stdout.write(' ' * {MAX_RESPONSE + 1})"):
            self.cli.write(body)
            self.assertEqual(self.get(), (403, {"error": "forbidden"}), body)

    def test_missing_binary_refused(self):
        self.start()                                # the fake CLI was never written
        self.assertFalse(os.path.exists(self.cli.path))
        self.assertEqual(self.get(), (403, {"error": "forbidden"}))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_defaults(self):
        c = parse_config(base_config(self.tmp.name))
        self.assertEqual((c.whois_backend, c.whois_socket, c.vpn_cli),
                         ("localapi", "/run/tailscale/tailscaled.sock",
                          "/Applications/Tailscale.app/Contents/MacOS/Tailscale"))
        w = client_from_config(c)
        self.assertEqual((w.backend, w.socket_path), ("localapi", DEFAULT_SOCKET))
        self.assertEqual(w.timeout, 2.0)
        self.assertEqual(w.cache_ttl, 30.0)

    def test_vpn_cli_accepted_without_the_file(self):
        c = parse_config(base_config(self.tmp.name, whois_backend="vpn_cli",
                                     vpn_cli=os.path.join(self.tmp.name, "absent")))
        self.assertEqual(c.vpn_cli, os.path.join(self.tmp.name, "absent"))
        c = parse_config(base_config(self.tmp.name, whois_backend="vpn_cli"))
        w = client_from_config(c)
        self.assertEqual((w.backend, w.cli_path), ("vpn_cli", DEFAULT_VPN_CLI))

    def test_custom_paths(self):
        c = parse_config(base_config(self.tmp.name, whois_socket="/var/run/ts/x.sock",
                                     vpn_cli="/opt/ts/bin/vpn"))
        self.assertEqual((c.whois_socket, c.vpn_cli), ("/var/run/ts/x.sock",
                                                             "/opt/ts/bin/vpn"))

    def test_bad_values(self):
        for over in ({"whois_backend": "socket"}, {"whois_backend": ""},
                     {"whois_backend": None}, {"whois_backend": 1},
                     {"whois_backend": "LOCALAPI"},
                     {"whois_socket": "run/vpn/tailscaled.sock"},
                     {"whois_socket": "~/tailscaled.sock"}, {"whois_socket": ""},
                     {"whois_socket": 5},
                     {"vpn_cli": "VPN"}, {"vpn_cli": "./VPN"},
                     {"vpn_cli": "~/bin/vpn"}, {"vpn_cli": ["/bin/x"]},
                     {"vpn_cli": "/bin/x\x00y"}):
            with self.assertRaises(ConfigError, msg=repr(over)):
                parse_config(base_config(self.tmp.name, **over))

    def test_client_refuses_bad_backend(self):
        with self.assertRaises(ValueError):
            WhoisClient(backend="status")
        with self.assertRaises(ValueError):
            WhoisClient(backend="vpn_cli", cli_path="vpn")

    def test_old_config_object_gets_defaults(self):
        class Old:
            pass
        w = client_from_config(Old())
        self.assertEqual((w.backend, w.socket_path), ("localapi", DEFAULT_SOCKET))

    def test_config_dataclass_defaults(self):
        c = Config(server_id="linux", listen_host="100.100.100.1", listen_port=1,
                   owner_login=OWNER, self_node=SELF)
        self.assertEqual(c.whois_backend, "localapi")

    def test_example_config_has_the_keys_at_their_defaults(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "examples", "bridge.example.json")) as f:
            data = json.load(f)
        self.assertEqual(data.get("whois_backend"), "localapi")
        self.assertEqual(data.get("whois_socket"), DEFAULT_SOCKET)
        self.assertEqual(data.get("vpn_cli"), DEFAULT_VPN_CLI)


class CLICommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write_config(self, **over):
        path = os.path.join(self.tmp.name, "bridge.json")
        with open(path, "w") as f:
            json.dump(base_config(self.tmp.name, **over), f)
        return path

    def run_cli(self, argv, whois=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = main(argv, whois=whois, out=out)
        return code, out.getvalue(), err.getvalue()

    def test_check_config_prints_backend(self):
        code, out, _ = self.run_cli(["--config", self.write_config(), "check-config"])
        self.assertEqual(code, 0)
        self.assertIn("whois backend: localapi (socket /run/tailscale/tailscaled.sock)", out)
        code, out, _ = self.run_cli(["check-config", "--config",
                                     self.write_config(whois_backend="vpn_cli")])
        self.assertEqual(code, 0)
        self.assertIn("whois backend: vpn_cli "
                      "(/Applications/Tailscale.app/Contents/MacOS/Tailscale)", out)

    def test_check_config_bad_backend(self):
        code, _, err = self.run_cli(["--config", self.write_config(whois_backend="up"),
                                     "check-config"])
        self.assertEqual(code, 1)
        self.assertIn("whois_backend", err)

    def test_devices_config_after_subcommand(self):
        path = self.write_config()
        devices = os.path.join(self.tmp.name, "devices.json")
        code, out, err = self.run_cli(["devices", "add", "iPad", "nIPAD1CNTRL", "--config", path])
        self.assertEqual(code, 0, err)
        self.assertEqual([d.node for d in load_devices(devices, SELF)], ["nIPAD1CNTRL"])
        code, out, _ = self.run_cli(["devices", "list", "--config", path])
        self.assertEqual(code, 0)
        self.assertIn("iPad\tnIPAD1CNTRL", out)
        code, out, _ = self.run_cli(["devices", "remove", "iPad", "--config", path])
        self.assertEqual(code, 0)
        self.assertEqual(load_devices(devices, SELF), [])
        # And still before `devices`.
        code, out, _ = self.run_cli(["--config", path, "devices", "list"])
        self.assertEqual(code, 0)

    def test_devices_add_by_ip_uses_configured_cli_backend(self):
        cli = FakeCLI(self.tmp.name)
        cli.answer(whois_answer(stable="nIPAD1CNTRL", name="ipad.example.ts.net."))
        path = self.write_config(whois_backend="vpn_cli", vpn_cli=cli.path)
        code, out, err = self.run_cli(["devices", "add", "iPad", "100.64.0.9", "--config", path])
        self.assertEqual(code, 0, err)
        self.assertIn("nIPAD1CNTRL (ipad.example.ts.net)", out)
        self.assertEqual(cli.runs()[0]["argv"][1:], ["whois", "--json", "100.64.0.9"])


class SourceScanTests(unittest.TestCase):
    """whois.py never names the VPN's token/state files and never runs another subcommand."""

    FORBIDDEN_FRAGMENTS = ("io.vpn", "/Library/VPN", "/var/lib/vpn",
                           "Library/Containers", "tailscaled.state", "Group Containers",
                           ".vpn", "authkey", "auth-key", "auth_key")
    FORBIDDEN_WORDS = ("status", "up", "down", "login", "logout", "set", "cert", "serve",
                       "funnel", "ssh", "file", "switch", "debug", "netcheck", "ping",
                       "configure", "lock", "web", "update")

    def setUp(self):
        with open(WHOIS_PY, encoding="utf-8") as f:
            self.src = f.read()

    def test_no_state_or_token_paths(self):
        lower = self.src.lower()
        for frag in self.FORBIDDEN_FRAGMENTS:
            self.assertNotIn(frag.lower(), lower, frag)

    def test_no_other_subcommand_strings(self):
        for w in ("status", "up", "login"):
            self.assertNotIn(f'"{w}"', self.src)
            self.assertNotIn(f"'{w}'", self.src)
        consts = {n.value for n in ast.walk(ast.parse(self.src))
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for w in self.FORBIDDEN_WORDS:
            self.assertNotIn(w, consts, w)
        self.assertIn("whois", consts)

    def test_argv_helper(self):
        self.assertEqual(whois_mod.cli_argv("/x/VPN", "100.64.0.9:41000"),
                         ["/x/VPN", "whois", "--json", "100.64.0.9:41000"])


if __name__ == "__main__":
    unittest.main()
