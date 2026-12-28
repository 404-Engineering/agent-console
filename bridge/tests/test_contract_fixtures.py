"""SK1f: tools/dump_contract_fixtures.py keeps working as the bridge changes.

The dump runs the real app on 127.0.0.1 port 0 with a fake herdr and fake whois (the AP2 and
streaming harnesses) and writes the real JSON the Swift Kit decodes. This test runs it into a
temp folder and checks the file list, that every file is JSON, the status codes recorded, and that
no real names or secrets got in.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import importlib.util
import json
import os
import re
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(os.path.dirname(HERE)), "tools", "dump_contract_fixtures.py")

# Anything that looks like a real name, a real vpn address or a secret.
FORBIDDEN = [r"/home/(?!user\b)", r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b",
             r"[\w.-]+@(?!example\.)[\w-]+\.\w+", r"ghp_|glpat|tskey|sk-ant", r"\.ts\.net(?<!example\.ts\.net)"]


def load_tool():
    spec = importlib.util.spec_from_file_location("dump_contract_fixtures", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DumpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = load_tool()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = os.path.join(cls.tmp.name, "real")
        cls.rc = cls.tool.main(["dump", cls.out])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_dump_succeeds_and_writes_every_expected_file(self):
        self.assertEqual(self.rc, 0)
        for name in self.tool.EXPECTED:
            with self.subTest(name=name):
                self.assertTrue(os.path.exists(os.path.join(self.out, name + ".json")), name)

    def test_every_file_is_json_and_indexed(self):
        with open(os.path.join(self.out, "_index.json")) as f:
            index = json.load(f)
        files = sorted(n[:-5] for n in os.listdir(self.out) if n != "_index.json")
        self.assertEqual(files, sorted(index))
        for name in files:
            with open(os.path.join(self.out, name + ".json")) as f:
                self.assertIsInstance(json.load(f), dict, name)

    def test_statuses_match_the_route(self):
        with open(os.path.join(self.out, "_index.json")) as f:
            index = json.load(f)
        want = {"state": 200, "pending_approve": 202, "pending_lifecycle_start": 202,
                "error_forbidden": 403, "error_not_found": 404, "error_older_than_retention": 410,
                "error_rate_limited_search": 429, "error_rate_limited_control": 429,
                "error_use_approve": 409, "error_secret_text": 422, "error_not_open": 409}
        for name, status in want.items():
            self.assertEqual(index[name]["status"], status, name)

    def test_stream_messages_have_their_types(self):
        for name, typ in (("stream_snapshot", "snapshot"), ("stream_changes", "changes"),
                          ("stream_frame", "frame"), ("stream_heartbeat", "heartbeat"),
                          ("stream_pong", "pong"), ("stream_opened", "stream_opened"),
                          ("stream_closed", "stream_closed"), ("stream_error", "error"),
                          ("stream_flow", "flow")):
            with open(os.path.join(self.out, name + ".json")) as f:
                self.assertEqual(json.load(f)["type"], typ, name)

    def test_no_real_names_or_secrets(self):
        for fn in os.listdir(self.out):
            with open(os.path.join(self.out, fn)) as f:
                text = f.read()
            for pat in FORBIDDEN:
                with self.subTest(file=fn, pattern=pat):
                    self.assertIsNone(re.search(pat, text), "%s matches %s" % (fn, pat))


if __name__ == "__main__":
    unittest.main()
