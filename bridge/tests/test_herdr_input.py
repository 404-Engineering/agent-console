"""herdr_input.HerdrInputClient against the fake herdr only (never the real socket)."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import re
import tempfile
import unittest

from console_bridge import herdr_input
from console_bridge.herdr_client import HerdrClient, HerdrError
from console_bridge.herdr_input import (CONSTRUCT_KEY, INPUT_METHODS, HerdrInputClient,
                                        InputRefused)

from tests.fake_herdr import FakeHerdr

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(os.path.dirname(HERE), "console_bridge")
SNAP = os.path.join(HERE, "fixtures", "herdr", "snapshot.json")


class InputFakeHerdr(FakeHerdr):
    """The B2 fake, plus answers for the three input methods (recorded, never acted on).

    `input_errors`: {method: error code} answered instead of success.
    `next_snapshots`: snapshots handed out (in order) by the next session.snapshot calls.
    """

    def __init__(self, snapshot, screens=None):
        self.input_errors = {}
        self.next_snapshots = []
        super().__init__(snapshot, screens)

    def _handle(self, conn, req):
        method = req.get("method")
        if method in INPUT_METHODS:
            with self._lock:
                self.requests.append((method, req.get("params", {})))
            code = self.input_errors.get(method)
            if code:
                self._send(conn, {"id": req["id"], "error": {"code": code, "message": "fake"}})
            else:
                self._send(conn, {"id": req["id"], "result": {"type": "ok"}})
            return
        if method == "session.snapshot":
            with self._lock:
                if self.next_snapshots:
                    self.snapshot = self.next_snapshots.pop(0)
        return super()._handle(conn, req)

    def inputs(self):
        with self._lock:
            return [(m, p) for m, p in self.requests if m in INPUT_METHODS]


def load_snapshot():
    with open(SNAP) as f:
        return json.load(f)


class InputClientTest(unittest.TestCase):
    def setUp(self):
        self.fake = InputFakeHerdr(load_snapshot())
        self.addCleanup(self.fake.kill)
        self.assertTrue(self.fake.path.startswith(tempfile.gettempdir()))
        self.client = HerdrInputClient(self.fake.path, key=CONSTRUCT_KEY, timeout=2)

    def test_send_text_exact_params(self):
        self.client.send_text("w1:p2", "hello\nworld")
        self.assertEqual(self.fake.inputs(), [("pane.send_text", {"pane_id": "w1:p2", "text": "hello\nworld"})])

    def test_send_keys_exact_params(self):
        self.client.send_keys("w1:p2", ["esc", "ctrl+c", "1"])
        self.assertEqual(self.fake.inputs(),
                         [("pane.send_keys", {"pane_id": "w1:p2", "keys": ["esc", "ctrl+c", "1"]})])

    def test_agent_prompt_targets_the_pane(self):
        self.client.agent_prompt("w1:p2", "run the tests")
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {"target": "w1:p2", "text": "run the tests"})])

    def test_herdr_error_is_raised(self):
        self.fake.input_errors["agent.prompt"] = "agent_blocked"
        with self.assertRaises(HerdrError) as cm:
            self.client.agent_prompt("w1:p2", "x")
        self.assertEqual(cm.exception.code, "agent_blocked")

    def test_local_refusals_send_nothing(self):
        bad = [
            lambda: self.client.send_keys("w1:p2", ["ctrl+d"]),
            lambda: self.client.send_keys("w1:p2", ["a"]),
            lambda: self.client.send_keys("w1:p2", ["prefix+d"]),
            lambda: self.client.send_keys("w1:p2", []),
            lambda: self.client.send_keys("w1:p2", ["1"] * 9),
            lambda: self.client.send_keys("w1:p2", "esc"),
            lambda: self.client.send_text("w1:p2", "x\x1b[A"),
            lambda: self.client.send_text("w1:p2", "x\x03"),
            lambda: self.client.send_text("w1:p2", "x\r"),
            lambda: self.client.send_text("w1:p2", "\u009b"),
            lambda: self.client.send_text("w1:p2", ""),
            lambda: self.client.send_text("w1:p2", "   "),
            lambda: self.client.send_text("w1:p2", "x" * 4001),
            lambda: self.client.send_text("", "x"),
            lambda: self.client.send_text(None, "x"),
            lambda: self.client.agent_prompt("w1:p2 ", "x"),
            lambda: self.client._call("server.stop", {}),
            lambda: self.client._call("pane.send_input", {"pane_id": "w1:p2", "keys": ["enter"]}),
        ]
        for i, fn in enumerate(bad):
            with self.subTest(i=i):
                with self.assertRaises(InputRefused):
                    fn()
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.fake.requests, [])

    def test_only_three_methods(self):
        self.assertEqual(INPUT_METHODS, frozenset({"pane.send_text", "pane.send_keys", "agent.prompt"}))
        public = {n for n in dir(HerdrInputClient) if not n.startswith("_")}
        self.assertEqual(public, {"send_text", "send_keys", "agent_prompt"})

    def test_key_allow_list(self):
        self.assertEqual(herdr_input.KEY_ALLOW_LIST, frozenset(
            ["esc", "ctrl+c", "tab", "shift+tab", "up", "down", "left", "right", "enter"]
            + [str(d) for d in range(10)]))


class ConstructionAndNeverList(unittest.TestCase):
    def test_needs_the_construct_key(self):
        with self.assertRaises(PermissionError):
            HerdrInputClient("/nonexistent/h.sock")
        with self.assertRaises(PermissionError):
            HerdrInputClient("/nonexistent/h.sock", key=object())

    def test_only_control_uses_the_input_client(self):
        users = []
        for root, _dirs, files in os.walk(PKG):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as f:
                    src = f.read()
                if re.search(r"HerdrInputClient|herdr_input|CONSTRUCT_KEY", src):
                    users.append(os.path.relpath(path, PKG))
        self.assertEqual(sorted(users), ["control.py", "herdr_input.py"])

    def test_read_only_client_still_refuses_writes(self):
        client = HerdrClient("/nonexistent/h.sock")
        for method in ("pane.send_text", "pane.send_keys", "agent.prompt", "server.stop"):
            with self.assertRaises(ValueError):
                client._send(None, "x", method, {})

    def test_never_methods_are_not_named_anywhere_in_the_package(self):
        never = ("server.stop", "server.reload_config", "plugin.link", "integration.install",
                 "pane.edit_scrollback", "pane.close", "--takeover",
                 "pane.send_input", "agent.start", "workspace.close", "tab.close")
        for root, _dirs, files in os.walk(PKG):
            for name in files:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    src = f.read()
                code = re.sub(r'"""[\s\S]*?"""', "", src)          # docstrings may name them
                code = "\n".join(l.split("#")[0] for l in code.split("\n"))
                for m in never:
                    with self.subTest(file=name, method=m):
                        # an exact quoted string, so event names such as "pane.closed" pass
                        self.assertIsNone(re.search(r"[\"']%s[\"']" % re.escape(m), code))


if __name__ == "__main__":
    unittest.main()
