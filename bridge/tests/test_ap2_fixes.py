"""AP2 small fixes: env-style secret names, audit id fields kept, Controller tier1_only,
department_id on control / lifecycle audit lines, and search departments from a callable."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import shutil
import tempfile
import unittest

from console_bridge import audit_query as aq
from console_bridge import search as sx
from console_bridge.control import KEYS, TEXT, T1
from console_bridge.lifecycle import Lifecycle, RunResult
from console_bridge.readers.departments import parse_departments
from console_bridge.secret_filter import looks_secret

from tests.test_control import MAC_CALLER, ControllerCase
from tests import test_search as ts


class EnvStyleSecretTest(unittest.TestCase):
    CAUGHT = [
        "GITLAB_TOKEN=abcdefgh12345678",
        "export SECRET_KEY = 'aaaaaaaaaaaaaaaa'",
        "DJANGO_SECRET=zzzzzzzzzzzzzzzzzz",
        "OPENAI_KEY=x1y2z3x1y2z3x1",
        "  SLACK_BOT_TOKEN= hello-world-value-123",
        "DB_PASSWORD=correcthorsebattery",
        "MY_API_KEY_V2=0123456789abcdef",
    ]
    CLEAN = [
        "token = response.json()",
        "api_token = load()",                 # lowercase name, short value
        "MAX_TOKENS = 4096",                  # value under 12 characters
        "KEY=short",
        "PRIMARY_KEY = id",
        "the TOKEN is in the vault",
        "TOKEN_COUNT is 12345678901234",      # no '='
        "secret_sauce == 'abc'",
    ]

    def test_env_style_names_with_long_values_are_caught(self):
        for text in self.CAUGHT:
            with self.subTest(text=text):
                self.assertTrue(looks_secret(text))

    def test_ordinary_code_stays_visible(self):
        for text in self.CLEAN:
            with self.subTest(text=text):
                self.assertFalse(looks_secret(text))


class AuditIdFieldsTest(unittest.TestCase):
    HEX = "a" * 10 + "0123456789abcdef" * 3 + "b" * 6          # 64 hex characters
    TOKEN = "Zq3_x-9KpLmN0aBcDeFgHiJkLmNoPqRsT"                 # token_urlsafe(24) shape

    def test_known_id_fields_keep_their_value(self):
        row = {"hash": self.HEX, "prompt_hash": self.HEX, "pending_id": self.TOKEN,
               "text": "plain words"}
        self.assertEqual(aq.cut(row), row)

    def test_same_values_in_other_fields_are_still_cut(self):
        row = {"note": self.HEX, "text": "id " + self.TOKEN + "abcdefghijklmnop"}
        out = aq.cut(row)
        self.assertNotIn(self.HEX, out["note"])

    def test_id_fields_with_other_shapes_are_cut(self):
        row = {"pending_id": "glpat-EXAMPLEEXAMPLEEXAMPLE", "hash": "x " + self.HEX,
               "prompt_hash": "password=hunter2hunter2"}
        out = aq.cut(row)
        self.assertNotIn("glpat", out["pending_id"])
        self.assertNotIn(self.HEX, out["hash"])
        self.assertNotIn("hunter2", out["prompt_hash"])

    def test_nested_rows_keep_ids(self):
        rows = [{"pending_id": self.TOKEN}, {"x": {"hash": self.HEX}}]
        self.assertEqual(aq.cut(rows), rows)


class Tier1OnlyTest(ControllerCase):
    def control_lines(self):
        return [r for r, _ in self.audit.lines if r.get("event") == "control"]

    def test_tier1_text_still_sent(self):
        status, body = self.ctl.request(MAC_CALLER, TEXT, {"terminal_id": "term_aaa2", "text": "hi"},
                                        tier1_only=True)
        self.assertEqual((status, body["tier"]), (200, T1), body)
        self.assertEqual(len(self.fake.inputs()), 1)

    def test_higher_tier_refused_without_pending(self):
        cases = [(TEXT, {"terminal_id": "term_aaa3", "text": "ls"}, "3"),       # shell pane
                 (KEYS, {"terminal_id": "term_aaa2", "keys": ["esc"]}, "2"),    # keys
                 (TEXT, {"terminal_id": "term_ttt1", "text": "hi"}, "3T")]      # sensitive
        for action, body, tier in cases:
            with self.subTest(body=body):
                status, resp = self.ctl.request(MAC_CALLER, action, body, tier1_only=True)
                self.assertEqual((status, resp["code"]), (409, "not_tier1"), resp)
                self.assertEqual(self.control_lines()[-1]["tier"], tier)
        self.assertEqual(self.ctl.pending_for(MAC_CALLER)[1]["total"], 0)
        self.assertEqual(self.fake.inputs(), [])

    def test_default_still_makes_a_pending(self):
        status, _ = self.ctl.request(MAC_CALLER, TEXT, {"terminal_id": "term_aaa3", "text": "ls"})
        self.assertEqual(status, 202)


class ControlDepartmentIdTest(ControllerCase):
    def lines(self, event="control"):
        return [r for r, _ in self.audit.lines if r.get("event") == event]

    def test_every_control_line_has_the_key_and_the_pane_lines_have_the_value(self):
        self.ctl.request(MAC_CALLER, TEXT, {"terminal_id": "term_aaa2", "text": "go"})
        status, body = self.ctl.request(MAC_CALLER, KEYS, {"terminal_id": "term_ttt1", "keys": ["esc"]})
        self.assertEqual(status, 202, body)
        self.clock.t += 6
        p = body["pending"]
        status, _ = self.ctl.confirm(MAC_CALLER, {"id": p["id"], "hash": p["hash"],
                                                  "typed_name": "Sensitive"})
        self.assertEqual(status, 200)
        lines = self.lines()
        self.assertTrue(all("department_id" in l for l in lines), lines)
        by = [(l["action"], l["result"], l["department_id"]) for l in lines]
        self.assertIn(("text", "sent", "workshop"), by)
        self.assertIn(("keys", "pending", "sensitive"), by)
        self.assertIn(("keys", "sent", "sensitive"), by)
        self.assertIn(("sensitive_push", "pushed", "sensitive"), by)
        # the very first line is written before the pane is read: key present, value None
        self.assertIsNone(lines[0]["department_id"])

    def test_refusal_after_the_read_carries_the_department(self):
        self.ctl.request(MAC_CALLER, "approve", {"terminal_id": "term_aaa2", "option": "1",
                                                 "prompt_hash": "0" * 64})
        refused = [l for l in self.lines() if l["result"] == "refused"]
        self.assertEqual([(l["code"], l["department_id"]) for l in refused],
                         [("not_blocked", "workshop")])

    def test_expired_pending_line_carries_department(self):
        self.ctl.request(MAC_CALLER, KEYS, {"terminal_id": "term_aaa2", "keys": ["esc"]})
        self.clock.t += 120
        self.ctl.sweep()
        expired = [l for l in self.lines() if l["result"] == "expired"]
        self.assertEqual([l["department_id"] for l in expired], ["workshop"])


class LifecycleDepartmentIdTest(ControllerCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "agents")
        for name in ("workshop", "research", "sensitive"):
            os.makedirs(os.path.join(self.root, name), exist_ok=True)
        self.lc = Lifecycle(self.ctl, "linux", lambda: list(self.depts), self.root,
                            os.path.join(self.tmp, "pause"), self.notifier,
                            runner=lambda *a: RunResult(0, "ok\n"), clock=self.clock,
                            home="/home/user", push_async=False)

    def test_session_stop_lines_carry_department(self):
        status, body = self.lc.request_session_stop(MAC_CALLER, "term_aaa2")
        self.assertEqual(status, 202, body)
        p = body["pending"]
        status, body = self.ctl.confirm(MAC_CALLER, {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)
        lines = [r for r, _ in self.audit.lines if r.get("event") == "lifecycle"]
        self.assertTrue(all("department_id" in l for l in lines))
        self.assertEqual([(l["result"], l["department_id"]) for l in lines],
                         [("received", None), ("pending", "workshop"),
                          ("sending", "workshop"), ("sent", "workshop")])
        confirm = [r for r, _ in self.audit.lines if r.get("action") == "confirm"]
        self.assertTrue(confirm)

    def test_session_stop_refusal_after_read_carries_department(self):
        self.lc.request_session_stop(MAC_CALLER, "term_aaa3")           # a shell pane
        lines = [r for r, _ in self.audit.lines if r.get("event") == "lifecycle"]
        self.assertEqual(lines[-1]["result"], "refused")
        self.assertEqual(lines[-1]["department_id"], "workshop")


class SearchCallableDepartmentsTest(ts.Base):
    def test_rows_are_retagged_when_the_departments_change(self):
        current = []
        self.idx.close()
        self.idx = self.make_index(departments=lambda: list(current))
        self.write("s1.jsonl", ts.msg("user", "find the zebra", ts.NOW - 100))
        self.idx.update()
        self.assertEqual(self.q("zebra")["hits"][0]["department"], None)
        current.extend(ts.DEPTS)                       # departments.json appears
        self.idx.update()
        self.assertEqual(self.q("zebra")["hits"][0]["department"], "workshop")
        self.assertEqual(self.q("zebra", filters={"department": "workshop"})["total"], 1)
        current[:] = []                                # and goes away again
        self.idx.update()
        self.assertEqual(self.q("zebra")["hits"][0]["department"], None)

    def test_a_failing_source_does_not_stop_indexing(self):
        def boom():
            raise RuntimeError("x")
        self.idx.close()
        self.idx = self.make_index(departments=boom)
        self.write("s1.jsonl", ts.msg("user", "find the zebra", ts.NOW - 100))
        self.idx.update()
        self.assertEqual(self.q("zebra")["total"], 1)

    def test_transcript_open_line_has_event_and_department_id(self):
        self.write("abc.jsonl", ts.msg("user", "hello there", ts.NOW - 100))
        self.idx.update()
        self.idx.open_transcript("abc", "test-mac")
        rec = self.audit.records[-1]
        self.assertEqual((rec["event"], rec["department_id"]), ("transcript_open", "workshop"))


class ConfigKeysTest(unittest.TestCase):
    def cfg(self, **over):
        from tests.test_server import make_config
        return make_config("/tmp/ap2-config-test", **over)

    def test_read_only_defaults_true_and_must_be_bool(self):
        from console_bridge.config import ConfigError
        self.assertTrue(self.cfg().read_only)
        self.assertFalse(self.cfg(read_only=False).read_only)
        for bad in ("false", 0, None):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.cfg(read_only=bad)

    def test_peer_urls_vpn_or_loopback_only(self):
        from console_bridge.config import ConfigError
        ok = self.cfg(peer_health_urls={"mac": "http://100.100.100.2:8765/health"},
                      mac_sleep_is_normal=True)
        self.assertEqual(ok.peer_health_urls, (("mac", "http://100.100.100.2:8765/health"),))
        self.assertTrue(ok.mac_sleep_is_normal)
        self.assertEqual(self.cfg().peer_health_urls, ())
        for urls in ({"mac": "http://192.168.1.2:8765/health"}, {"mac": "http://example.com/health"},
                     {"mac": "ftp://100.100.100.2/health"}, {"mac": 5}, ["http://127.0.0.1/health"],
                     {"linux": "http://127.0.0.1:1/health"}, {"Mac!": "http://127.0.0.1:1/health"}):
            with self.subTest(urls=urls), self.assertRaises(ConfigError):
                self.cfg(peer_health_urls=urls)
        with self.assertRaises(ConfigError):
            self.cfg(mac_sleep_is_normal="yes")

    def test_search_retention_days(self):
        from console_bridge.config import ConfigError
        self.assertEqual(self.cfg().search_retention_days, 90)
        self.assertEqual(self.cfg(search_retention_days=30).search_retention_days, 30)
        for bad in (0, -1, 4000, "90", True, 1.5):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.cfg(search_retention_days=bad)

    def test_example_file_parses(self):
        import json
        from console_bridge.config import parse_config
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "examples", "bridge.example.json")) as f:
            c = parse_config(json.load(f))
        self.assertTrue(c.read_only)


if __name__ == "__main__":
    unittest.main()
