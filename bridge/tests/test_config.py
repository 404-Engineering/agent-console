import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge.config import (ConfigError, check_bind_address, load_config,
                                   parse_config)

GOOD = {
    "server_id": "linux",
    "listen_host": "100.100.100.1",
    "listen_port": 8765,
    "owner_login": "user@example.com",
    "self_node": "nSELF1CNTRL",
    "peer_nodes": ["nPEER1CNTRL"],
    "devices_path": "/tmp/example/devices.json",
    "audit_dir": "/tmp/example/audit",
}


def cfg(**over):
    d = dict(GOOD)
    d.update(over)
    return d


class BindAddressTests(unittest.TestCase):
    def test_vpn_v4_allowed(self):
        self.assertEqual(str(check_bind_address("100.100.100.60")), "100.100.100.60")
        check_bind_address("100.64.0.1")
        check_bind_address("100.127.255.254")

    def test_vpn_v6_allowed(self):
        check_bind_address("fd7a:115c:a1e0::1")

    def test_refusals(self):
        for host in ["0.0.0.0", "::", "192.168.1.50", "10.0.0.1", "8.8.8.8", "100.63.255.255",
                     "100.128.0.1", "fd7a:115c:a1e1::1", "2001:db8::1", "127.0.0.1", "::1",
                     "localhost", "server1", "", "100.64.0.0", "100.127.255.255"]:
            with self.subTest(host=host), self.assertRaises(ConfigError):
                check_bind_address(host)

    def test_loopback_only_with_test_flag(self):
        self.assertTrue(check_bind_address("127.0.0.1", allow_loopback_for_tests=True).is_loopback)
        check_bind_address("::1", allow_loopback_for_tests=True)
        # The test flag still refuses the all-addresses bind and LAN addresses.
        for host in ["0.0.0.0", "::", "192.168.1.50"]:
            with self.subTest(host=host), self.assertRaises(ConfigError):
                check_bind_address(host, allow_loopback_for_tests=True)


class ParseConfigTests(unittest.TestCase):
    def test_good(self):
        c = parse_config(cfg())
        self.assertEqual(c.server_id, "linux")
        self.assertEqual(c.peer_nodes, ("nPEER1CNTRL",))
        self.assertFalse(c.tls)
        self.assertEqual(c.devices_path, "/tmp/example/devices.json")

    def test_defaults(self):
        d = cfg()
        for k in ("peer_nodes", "devices_path", "audit_dir"):
            del d[k]
        c = parse_config(d)
        self.assertEqual(c.peer_nodes, ())
        self.assertTrue(c.devices_path.endswith("/.config/agent-console/devices.json"))
        self.assertTrue(c.audit_dir.endswith("/.local/state/agent-console/audit"))

    def test_app_keys_default_and_override(self):
        c = parse_config(cfg())
        self.assertTrue(c.state_dir.endswith("/.local/state/agent-console"))
        self.assertTrue(c.agents_root.endswith("/agents"))
        self.assertTrue(c.departments_path.endswith("/.config/agent-console/departments.json"))
        self.assertTrue(c.notify_path.endswith("/.config/agent-console/notify.json"))
        self.assertTrue(c.herdr_socket.endswith("/.config/herdr/herdr.sock"))
        self.assertTrue(c.herdr_bin.endswith("/.local/bin/herdr"))
        self.assertTrue(c.transcripts_root.endswith("/.claude/projects"))
        self.assertEqual(c.repos, ())
        c = parse_config(cfg(state_dir="/tmp/s", agents_root="/tmp/a", repos=["/tmp/r1", "/tmp/r2"],
                             herdr_socket="/tmp/h.sock"))
        self.assertEqual((c.state_dir, c.agents_root, c.herdr_socket), ("/tmp/s", "/tmp/a", "/tmp/h.sock"))
        self.assertEqual(c.repos, ("/tmp/r1", "/tmp/r2"))

    def test_app_keys_refuse_bad_values(self):
        for over in ({"state_dir": ""}, {"agents_root": 5}, {"repos": "x"}, {"repos": [""]},
                     {"departments_path": None}):
            with self.assertRaises(ConfigError, msg=str(over)):
                parse_config(cfg(**over))

    def test_refusals(self):
        bad = [
            cfg(listen_host="0.0.0.0"), cfg(listen_host="127.0.0.1"),
            cfg(listen_host="192.168.1.50"), cfg(listen_host="server1"),
            cfg(listen_port=0), cfg(listen_port=70000), cfg(listen_port="8765"),
            cfg(listen_port=True), cfg(server_id="Linux"), cfg(server_id=""),
            cfg(owner_login=""), cfg(owner_login="a b"), cfg(owner_login="tagged-devices"),
            cfg(self_node="n-bad!"), cfg(self_node=5), cfg(peer_nodes="nPEER1CNTRL"),
            cfg(peer_nodes=["nSELF1CNTRL"]), cfg(peer_nodes=["x"]),
            cfg(peer_nodes=["nPEER1CNTRL", "nPEER1CNTRL"]),
            cfg(tls_cert="/x/cert.pem"), cfg(tls_key="/x/key.pem"),
            cfg(devices_path=""), cfg(allow_loopback_for_tests=True), cfg(extra=1),
        ]
        for d in bad:
            with self.subTest(d=d), self.assertRaises(ConfigError):
                parse_config(d)
        for key in ("server_id", "listen_host", "listen_port", "owner_login", "self_node"):
            d = cfg()
            del d[key]
            with self.subTest(missing=key), self.assertRaises(ConfigError):
                parse_config(d)
        with self.assertRaises(ConfigError):
            parse_config([])

    def test_tls_pair(self):
        c = parse_config(cfg(tls_cert="/x/cert.pem", tls_key="/x/key.pem"))
        self.assertTrue(c.tls)


class LoadConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "bridge.json")

    def test_load(self):
        with open(self.path, "w") as f:
            json.dump(cfg(), f)
        self.assertEqual(load_config(self.path).listen_port, 8765)

    def test_missing_file(self):
        with self.assertRaisesRegex(ConfigError, "not found"):
            load_config(self.path)

    def test_bad_json(self):
        with open(self.path, "w") as f:
            f.write("{nope")
        with self.assertRaisesRegex(ConfigError, "not valid JSON"):
            load_config(self.path)

    def test_message_names_file(self):
        with open(self.path, "w") as f:
            json.dump(cfg(listen_host="0.0.0.0"), f)
        with self.assertRaisesRegex(ConfigError, "bridge.json.*0.0.0.0"):
            load_config(self.path)

    def test_example_file_is_valid(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        c = load_config(os.path.join(here, "examples", "bridge.example.json"))
        self.assertEqual(c.server_id, "linux")


if __name__ == "__main__":
    unittest.main()
