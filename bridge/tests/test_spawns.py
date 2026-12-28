import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import tempfile
import unittest

from console_bridge import spawns as sp

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "graph", "spawns_sample.jsonl")


class SpawnsTests(unittest.TestCase):
    def setUp(self):
        self.set = sp.load_spawns(FIX, "workshop")
        self.by_id = {r.child_id: r for r in self.set.records}

    def test_records_and_counts(self):
        self.assertEqual(sorted(self.by_id), ["E1", "E3", "J1"])
        self.assertEqual(self.set.malformed, 2)       # "not json" and the bad ts
        self.assertEqual(self.set.orphan_exits, 1)    # exit for NOPE

    def test_fields(self):
        r = self.by_id["E1"]
        self.assertEqual((r.machine, r.parent, r.parent_session, r.pid, r.model),
                         ("linux", "w1:p1", "sess-pm-1", 1111, "claude-sonnet-5-5"))
        self.assertEqual(r.brief, "briefs/example-spawned.md")
        self.assertEqual(r.department_id, "workshop")
        self.assertEqual(r.ts, 1797584400.0)

    def test_exit_merged(self):
        r = self.by_id["E1"]
        self.assertTrue(r.exited)
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(r.exit_ts, 1797586200.0)
        self.assertFalse(self.by_id["E3"].exited)

    def test_job_field(self):
        self.assertEqual(self.by_id["J1"].job, "example.nightly")

    def test_unknown_fields_dropped(self):
        self.assertNotIn("SECRET-PROMPT-TEXT", repr(self.set))

    def test_exit_closes_latest_open_start(self):
        text = ('{"ts":"2026-12-18T09:00:00Z","child_id":"A"}\n'
                '{"event":"exit","child_id":"A","code":1}\n'
                '{"ts":"2026-12-18T10:00:00Z","child_id":"A"}\n')
        s = sp.parse_spawns(text)
        self.assertEqual([r.exited for r in s.records], [True, False])

    def test_bad_types(self):
        text = ('{"ts":"2026-12-18T09:00:00Z","child_id":"A","pid":"12"}\n'
                '[1,2]\n'
                '{"event":"exit","child_id":"A","code":"x"}\n'
                '{"ts":"2026-12-18T09:00:00Z","child_id":7}\n')
        s = sp.parse_spawns(text)
        self.assertEqual(len(s.records), 1)
        self.assertIsNone(s.records[0].pid)
        self.assertEqual(s.malformed, 3)

    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            s = sp.load_spawns(os.path.join(d, "nope.jsonl"))
        self.assertEqual((s.records, s.malformed), ([], 0))


if __name__ == "__main__":
    unittest.main()
