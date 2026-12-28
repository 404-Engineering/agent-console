import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import unittest

from console_bridge.auth import ROLE_DEVICE, ROLE_PEER, decide
from console_bridge.config import parse_config
from console_bridge.whois import Identity

OWNER = "user@example.com"
CONFIG = parse_config({
    "server_id": "linux", "listen_host": "100.100.100.1", "listen_port": 8765,
    "owner_login": OWNER, "self_node": "nSELF1CNTRL", "peer_nodes": ["nPEER1CNTRL"],
    "devices_path": "/tmp/example/devices.json", "audit_dir": "/tmp/example/audit",
})
DEVICES = {"nMAC1CNTRL": "Mac", "nIPH1CNTRL": "iPhone"}


def ident(node="nMAC1CNTRL", user=OWNER, tags=()):
    return Identity(user=user, node=node, name="host.example.ts.net", tags=tuple(tags))


class DecideTests(unittest.TestCase):
    def check(self, identity, method="GET", path="/v1/whoami", devices=DEVICES, err=None):
        return decide(identity, CONFIG, devices, method, path, devices_error=err)

    def test_listed_owner_device_allowed(self):
        d = self.check(ident())
        self.assertTrue(d.allowed)
        self.assertEqual((d.role, d.device_name, d.reason), (ROLE_DEVICE, "Mac", None))
        for method, path in [("GET", "/health"), ("POST", "/v1/anything"), ("GET", "/nope")]:
            self.assertTrue(self.check(ident("nIPH1CNTRL"), method, path).allowed)

    def test_whois_failed(self):
        d = self.check(None)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason, "whois failed")
        self.assertFalse(self.check(ident(node="")).allowed)

    def test_tagged_refused(self):
        for user in (OWNER, "tagged-devices"):
            d = self.check(ident(user=user, tags=["tag:monitor"]))
            self.assertEqual((d.allowed, d.reason), (False, "tagged node"))
        # Tagged even on /health, and even if its node were listed.
        d = self.check(ident(tags=["tag:x"]), path="/health")
        self.assertEqual(d.reason, "tagged node")

    def test_wrong_user_refused(self):
        d = self.check(ident(user="someone@example.org"))
        self.assertEqual((d.allowed, d.reason), (False, "wrong user"))
        self.assertFalse(self.check(ident(user="USER@example.com")).allowed)

    def test_unlisted_refused(self):
        d = self.check(ident(node="nOTHER1CNTRL"))
        self.assertEqual((d.allowed, d.reason), (False, "node not listed"))
        self.assertFalse(self.check(ident(node="nOTHER1CNTRL"), path="/health").allowed)

    def test_self_node_refused_even_if_listed(self):
        devices = dict(DEVICES, nSELF1CNTRL="Linux")
        for path in ("/health", "/v1/whoami"):
            d = self.check(ident(node="nSELF1CNTRL"), path=path, devices=devices)
            self.assertEqual((d.allowed, d.reason), (False, "self node"))

    def test_peer_health_only(self):
        d = self.check(ident(node="nPEER1CNTRL"), path="/health")
        self.assertTrue(d.allowed)
        self.assertEqual((d.role, d.device_name), (ROLE_PEER, None))
        # Servers will carry tag:agent-server: still health-only, still allowed.
        d = self.check(ident(node="nPEER1CNTRL", user="tagged-devices",
                             tags=["tag:agent-server"]), path="/health")
        self.assertTrue(d.allowed)
        for method, path in [("GET", "/v1/whoami"), ("POST", "/health"), ("GET", "/health/"),
                             ("GET", "/healthz"), ("HEAD", "/health")]:
            d = self.check(ident(node="nPEER1CNTRL"), method, path)
            self.assertEqual((d.allowed, d.reason), (False, "peer node: health only"),
                             (method, path))
        # A peer listed as a device too is still health-only.
        d = self.check(ident(node="nPEER1CNTRL"), devices=dict(DEVICES, nPEER1CNTRL="Mac2"))
        self.assertFalse(d.allowed)

    def test_device_list_error_fails_closed(self):
        d = self.check(ident(), err="bad file")
        self.assertEqual((d.allowed, d.reason), (False, "device list error"))
        # The peer health check does not depend on the device list.
        self.assertTrue(self.check(ident(node="nPEER1CNTRL"), path="/health", err="bad").allowed)


if __name__ == "__main__":
    unittest.main()
