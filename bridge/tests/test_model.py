import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import unittest

from console_bridge.model import Server, Session, Workspace

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "herdr", "snapshot.json")


def snap():
    with open(FIX, encoding="utf-8") as fh:
        return json.load(fh)


class ModelTests(unittest.TestCase):
    def test_session_merges_pane_and_agent(self):
        s = snap()
        sess = Session.from_herdr("linux", s["panes"][0], s["agents"][0], now=50.0)
        self.assertEqual(sess.key, ("linux", "term_aaa1"))
        self.assertEqual(sess.name, "pm")
        self.assertEqual(sess.state_change_seq, 5)
        self.assertEqual(sess.completion_seq, 2)
        self.assertEqual(sess.herdr_status, "working")
        self.assertEqual(sess.revision, 10)
        self.assertEqual(sess.last_output_at, 50.0)
        self.assertIsNone(sess.department_id)
        self.assertTrue(sess.had_agent)

    def test_session_without_agent_record(self):
        s = snap()
        sess = Session.from_herdr("linux", s["panes"][3])
        self.assertIsNone(sess.agent)
        self.assertIsNone(sess.agent_session)
        self.assertFalse(sess.had_agent)

    def test_session_to_dict_has_plan_field_names(self):
        s = snap()
        d = Session.from_herdr("linux", s["panes"][0], s["agents"][0]).to_dict()
        for key in ("server_id", "terminal_id", "pane_id", "tab_id", "workspace_id", "agent", "name",
                    "terminal_title", "cwd", "foreground_cwd", "herdr_status", "agent_session",
                    "state_change_seq", "completion_seq", "revision", "last_output_at", "prompt_card",
                    "suggestion_suspected", "last_sent", "department_id", "state", "duplicate", "stale"):
            self.assertIn(key, d)
        json.dumps(d)

    def test_workspace(self):
        w = Workspace.from_herdr("linux", snap()["workspaces"][0])
        d = w.to_dict()
        self.assertEqual((d["workspace_id"], d["label"], d["herdr_status"]), ("w1", "workshop", "working"))
        self.assertIsNone(d["department_id"])

    def test_server_to_dict(self):
        d = Server(id="linux", herdr_version="0.9.5", protocol=22, reachable=True).to_dict()
        self.assertEqual((d["id"], d["name"], d["herdr_version"], d["protocol"]), ("linux", "linux", "0.9.5", 22))
        json.dumps(d)


if __name__ == "__main__":
    unittest.main()
