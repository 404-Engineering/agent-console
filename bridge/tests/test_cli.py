import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr

from console_bridge.cli import main
from console_bridge.devices import Device, load_devices, save_devices
from console_bridge.whois import WhoisClient
from tests.test_whois import FakeLocalAPI, whois_answer

OWNER = "user@example.com"
SELF = "nSELF1CNTRL"
PEER = "nPEER1CNTRL"
BRIDGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.devices_path = os.path.join(self.tmp.name, "devices.json")
        self.config_path = self.write_config()
        self.api = FakeLocalAPI({
            "100.100.100.2": whois_answer(stable="nMAC1CNTRL"),
            "100.100.100.3": whois_answer(login="tagged-devices", stable="nTP1CNTRL",
                                          tags=["tag:monitor"]),
            "100.100.100.4": whois_answer(login="other@example.org", stable="nOTH1CNTRL"),
            "100.100.100.1": whois_answer(stable=SELF),
            "100.100.100.9": whois_answer(stable=PEER),
        })
        self.addCleanup(self.api.close)
        self.whois = WhoisClient(self.api.socket_path, timeout=1)

    def write_config(self, **over):
        d = {"server_id": "linux", "listen_host": "100.100.100.1", "listen_port": 8765,
             "owner_login": OWNER, "self_node": SELF, "peer_nodes": [PEER],
             "devices_path": self.devices_path,
             "audit_dir": os.path.join(self.tmp.name, "audit")}
        d.update(over)
        path = os.path.join(self.tmp.name, "bridge.json")
        with open(path, "w") as f:
            json.dump(d, f)
        return path

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = main(["--config", self.config_path, *argv], whois=self.whois, out=out)
        return code, out.getvalue(), err.getvalue()

    def test_check_config(self):
        code, out, _ = self.run_cli("check-config")
        self.assertEqual(code, 0)
        self.assertIn("would bind to http://100.100.100.1:8765", out)
        self.assertIn("0 device(s)", out)

    def test_check_config_subcommand_flag(self):
        out = io.StringIO()
        self.assertEqual(main(["check-config", "--config", self.config_path], out=out), 0)

    def test_check_config_refuses_bad_bind(self):
        for host in ("0.0.0.0", "192.168.1.50", "127.0.0.1"):
            self.write_config(listen_host=host)
            code, _, err = self.run_cli("check-config")
            self.assertEqual(code, 1, host)
            self.assertIn("refusing to listen", err)

    def test_check_config_bad_device_list(self):
        with open(self.devices_path, "w") as f:
            json.dump({"devices": [{"name": "Linux", "node": SELF}]}, f)
        code, out, _ = self.run_cli("check-config")
        self.assertEqual(code, 1)
        self.assertIn("INVALID", out)

    def test_serve_refuses_bad_bind_without_binding(self):
        self.write_config(listen_host="0.0.0.0")
        code, _, err = self.run_cli("serve")
        self.assertEqual(code, 1)
        self.assertIn("0.0.0.0", err)

    def test_devices_add_by_node_list_remove(self):
        self.assertEqual(self.run_cli("devices", "add", "Mac", "nMAC1CNTRL")[0], 0)
        code, out, _ = self.run_cli("devices", "list")
        self.assertEqual((code, out), (0, "Mac\tnMAC1CNTRL\n"))
        self.assertEqual(self.run_cli("devices", "remove", "Mac")[0], 0)
        self.assertEqual(load_devices(self.devices_path, SELF), [])
        code, _, err = self.run_cli("devices", "remove", "Mac")
        self.assertEqual(code, 1)
        self.assertIn("no device", err)

    def test_devices_add_by_ip(self):
        code, out, _ = self.run_cli("devices", "add", "Mac", "100.100.100.2")
        self.assertEqual(code, 0, out)
        self.assertEqual(load_devices(self.devices_path, SELF), [Device("Mac", "nMAC1CNTRL")])
        self.assertEqual(self.api.requests[-1][1], "100.100.100.2")

    def test_devices_add_refusals(self):
        cases = [("Linux", SELF, "own node"), ("Linux", "100.100.100.1", "own node"),
                 ("TP", "100.100.100.3", "tagged"), ("X", "100.100.100.4", "another vpn user"),
                 ("Peer", PEER, "peer"), ("Y", "100.100.100.77", "whois"),
                 ("Z", "n-bad!", "node ID")]
        for name, arg, msg in cases:
            with self.subTest(arg=arg):
                code, _, err = self.run_cli("devices", "add", name, arg)
                self.assertEqual(code, 1)
                self.assertIn(msg, err)
        self.assertFalse(os.path.exists(self.devices_path))

    def test_devices_add_duplicate(self):
        save_devices(self.devices_path, [Device("Mac", "nMAC1CNTRL")], SELF)
        code, _, err = self.run_cli("devices", "add", "Mac", "nMAC2CNTRL")
        self.assertEqual(code, 1)
        self.assertIn("already", err)

    def test_missing_config(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = main(["--config", os.path.join(self.tmp.name, "nope.json"), "check-config"],
                        out=out)
        self.assertEqual(code, 1)
        self.assertIn("not found", err.getvalue())

    def test_module_entry_point(self):
        r = subprocess.run([sys.executable, "-m", "console_bridge", "--config", self.config_path,
                            "check-config"], cwd=BRIDGE_DIR, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would bind to", r.stdout)

    def test_no_loopback_flag_exists(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            main(["--config", self.config_path, "serve", "--allow-loopback"])


if __name__ == "__main__":
    unittest.main()
