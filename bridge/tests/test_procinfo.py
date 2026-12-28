import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import unittest
from datetime import timezone

from console_bridge import procinfo as pi

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "graph")


def ps_text():
    with open(os.path.join(FIX, "ps_sample.txt"), encoding="utf-8") as fh:
        return fh.read()


class ParsePromptTests(unittest.TestCase):
    def test_id_and_brief_skip_common(self):
        text = "You are engineer B2b. Read briefs/x-common.md and briefs/x-graph.md in full"
        self.assertEqual(pi.parse_engineer_prompt(text), ("B2b", "x-graph"))

    def test_only_common_falls_back_to_it(self):
        self.assertEqual(pi.parse_engineer_prompt("You are engineer A. Read briefs/y-common.md"),
                         ("A", "y-common"))

    def test_no_match(self):
        self.assertEqual(pi.parse_engineer_prompt("hello"), (None, None))
        self.assertEqual(pi.parse_engineer_prompt(None), (None, None))

    def test_id_with_dash(self):
        self.assertEqual(pi.parse_engineer_prompt("You are engineer r2-B. Read briefs/z.md")[0], "r2-B")


class ParsePsTests(unittest.TestCase):
    def setUp(self):
        self.table = pi.parse_ps(ps_text(), tz=timezone.utc)

    def test_skips_header_and_garbage(self):
        self.assertEqual(set(self.table), {1, 2000, 2100, 2110, 3000, 3001, 3100, 3200, 4000, 5000})

    def test_start_time(self):
        self.assertEqual(self.table[3001].started, 1797588005.0)  # 2026-12-18 10:00:05 UTC

    def test_claude_detection(self):
        self.assertTrue(self.table[2110].is_claude)
        self.assertFalse(self.table[2110].is_print)
        self.assertTrue(self.table[3001].is_print)
        self.assertFalse(self.table[3000].is_claude)  # bash -c mentions claude -p but is not it
        self.assertFalse(self.table[5000].is_claude)

    def test_engineer_fields(self):
        p = self.table[3001]
        self.assertEqual((p.engineer_id, p.brief, p.model), ("B9", "example-graph", "claude-sonnet-5-5"))

    def test_prompt_text_not_kept(self):
        for p in self.table.values():
            self.assertNotIn("SECRET-PROMPT-TEXT", repr(p))
            self.assertFalse(hasattr(p, "args"))

    def test_run_ps_uses_runner(self):
        calls = []

        class Done:
            returncode = 0
            stdout = "X"

        def runner(cmd, **kw):
            calls.append((cmd, kw))
            return Done()

        self.assertEqual(pi.run_ps(runner), "X")
        self.assertEqual(calls[0][0][0], "ps")
        self.assertEqual(calls[0][1]["env"]["LC_ALL"], "C")

    def test_run_ps_failure_is_empty(self):
        def boom(cmd, **kw):
            raise OSError("no ps")
        self.assertEqual(pi.run_ps(boom), "")


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.table = pi.parse_ps(ps_text(), tz=timezone.utc)
        self.panes = pi.pane_pid_map({
            "t-pm": {"shell_pid": 2100, "foreground_processes": [{"pid": 2110, "name": "claude"}]},
            "t-other": {"shell_pid": 9999, "foreground_processes": []},
        })

    def by_id(self, found):
        return {e.engineer_id: e for e in found}

    def test_pane_pid_map(self):
        self.assertEqual(self.panes[2110], ("t-pm", "foreground"))
        self.assertEqual(self.panes[2100], ("t-pm", "shell"))

    def test_engineer_linked_to_pane_through_bash(self):
        e = self.by_id(pi.find_engineers(self.table, self.panes))["B9"]
        self.assertEqual(e.terminal_id, "t-pm")
        self.assertEqual(e.chain, (3001, 3000, 2110))
        self.assertEqual(e.parent_pid, 2110)
        self.assertIsNone(e.parent_engineer_pid)

    def test_nested_engineer_has_engineer_parent(self):
        e = self.by_id(pi.find_engineers(self.table, self.panes))["N1"]
        self.assertEqual(e.parent_engineer_pid, 3001)
        self.assertEqual(e.terminal_id, "t-pm")

    def test_shell_fallback(self):
        e = self.by_id(pi.find_engineers(self.table, self.panes))["Z9"]
        self.assertEqual(e.terminal_id, "t-pm")  # parent is the pane's shell, no claude PM
        self.assertIsNone(e.parent_pid)

    def test_no_panes_means_unlinked(self):
        found = pi.find_engineers(self.table, {})
        self.assertEqual(len(found), 3)
        self.assertTrue(all(e.terminal_id is None for e in found))

    def test_ppid_loop_does_not_hang(self):
        table = pi.parse_ps("10 11 Fri Dec 18 10:00:00 2026 claude -p You are engineer L. Read briefs/a.md\n"
                            "11 10 Fri Dec 18 10:00:00 2026 bash\n", tz=timezone.utc)
        self.assertEqual(len(pi.find_engineers(table, {})), 1)


if __name__ == "__main__":
    unittest.main()
