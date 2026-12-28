import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime

from console_bridge.readers import kanban
from console_bridge.readers.waiting import WaitingItem

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "kanban", "agents")
GOOD_HASH = "0123456789abcdef0123456789abcdef01234567"


def item(body, dept="eng", status="open", iid="2026-12-18-eng-001", session=None):
    return WaitingItem(id=iid, status=status, kind="question", from_dept=dept,
                       created=datetime(2026, 12, 18, 9, 0), body=body, session=session)


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kanban-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "agents")
        shutil.copytree(FIXTURE, self.root)
        self.fake_repos = []

    def commit_exists(self, repo, h):
        self.fake_repos.append((repo, h))
        return h == GOOD_HASH

    def board(self, **kw):
        kw.setdefault("commit_exists", self.commit_exists)
        return kanban.read_board(self.root, **kw)

    def card(self, board, name):
        found = [c for c in board.cards if c.name == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_every_column_is_reachable(self):
        b = self.board(repos=["/fake/repo"], waiting_items=[item("Question about demo-d1-waiting")])
        cols = {n: [c.name for c in cs] for n, cs in b.columns().items()}
        self.assertEqual(list(cols), list(kanban.COLUMNS))
        self.assertIn("demo-a1-written", cols["Brief written"])
        self.assertIn("demo-b1-skeleton", cols["Running"])
        self.assertIn("demo-c1-exact", cols["Running"])
        self.assertEqual(cols["Waiting on you"], ["demo-d1-waiting"])
        self.assertIn("demo-e1-done", cols["Done"])
        self.assertIn("demo-g1-nocommit", cols["Done"])
        self.assertEqual(cols["Committed or pushed"], ["demo-f1-pushed"])

    def test_exact_vs_guessed_matching(self):
        b = self.board()
        c1 = self.card(b, "demo-c1-exact")
        self.assertFalse(c1.progress_guessed)
        self.assertFalse(c1.placement_guessed)
        b1 = self.card(b, "demo-b1-skeleton")
        self.assertTrue(b1.progress_guessed)
        self.assertTrue(b1.placement_guessed)
        self.assertTrue(b1.progress_file.endswith("notes/demo-b1-progress.md"))
        f1 = self.card(b, "demo-f1-pushed")
        self.assertTrue(f1.report_guessed)
        self.assertTrue(f1.report_file.endswith("notes/demo-f1-report.md"))

    def test_fields_title_model_engineer_project(self):
        b = self.board()
        c = self.card(b, "demo-b1-skeleton")
        self.assertEqual((c.title, c.model, c.engineer, c.project, c.department),
                         ("Brief B1: skeleton — engineer B1", "claude-opus-5-5", "b1", "demo", "eng"))
        self.assertEqual(self.card(b, "demo-c1-exact").model, "claude-haiku-5-5")
        e1 = self.card(b, "demo-e1-done")
        self.assertEqual((e1.model, e1.engineer), ("Sonnet 5.5", "e1"))  # no id: label kept
        self.assertEqual(self.card(b, "demo-i1-spawned").model, "Sonnet")

    def test_parse_model_shapes(self):
        self.assertEqual(kanban.parse_model("Model: Opus `claude-opus-5-5`. Score"), "claude-opus-5-5")
        self.assertEqual(kanban.parse_model("Model: Sonnet 5.5 (`claude-sonnet-5-5`). x"), "claude-sonnet-5-5")
        self.assertEqual(kanban.parse_model("**Model:** Haiku"), "Haiku")
        self.assertIsNone(kanban.parse_model("no model here"))

    def test_commit_check_only_with_repos_and_only_real_hashes(self):
        b = self.board()  # no repos: nothing is ever checked or committed
        self.assertEqual(self.fake_repos, [])
        self.assertEqual(self.card(b, "demo-f1-pushed").column, "Done")
        b = self.board(repos=["/fake/repo"])
        checked = {h for _, h in self.fake_repos}
        self.assertIn("dead8ee", checked)
        self.assertNotIn("defaced", checked)   # no digit
        self.assertNotIn("1234567", checked)   # no a-f letter
        self.assertEqual(self.card(b, "demo-f1-pushed").commit, GOOD_HASH)
        self.assertEqual(self.card(b, "demo-g1-nocommit").column, "Done")

    def test_git_commit_exists_is_read_only_cat_file(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return type("R", (), {"returncode": 0})()
        orig = kanban.subprocess.run
        kanban.subprocess.run = fake_run
        try:
            self.assertTrue(kanban.git_commit_exists("/r", "abc1234"))
        finally:
            kanban.subprocess.run = orig
        self.assertEqual(calls, [["git", "-C", "/r", "cat-file", "-e", "abc1234^{commit}"]])

    def test_unplaceable_and_malformed_go_to_brief_written_guessed(self):
        b = self.board()
        for name in ("demo-empty", "demo-nohead", "demo-binary"):
            c = self.card(b, name)
            self.assertEqual(c.column, "Brief written", name)
            self.assertTrue(c.placement_guessed, name)
        self.assertEqual(self.card(b, "demo-empty").malformed, "empty brief")
        self.assertEqual(self.card(b, "demo-nohead").malformed, "no heading")
        self.assertIn("cannot read", self.card(b, "demo-binary").malformed)
        self.assertEqual(self.card(b, "demo-empty").title, "demo-empty")
        reported = {os.path.basename(p) for p, _ in b.problems}
        self.assertEqual(reported, {"demo-empty.md", "demo-nohead.md", "demo-binary.md"})

    def test_reference_briefs_are_left_off_the_board(self):
        # AP1: files named *-common.md and briefs with a "Kind: reference" line are not work items.
        b = self.board()
        self.assertNotIn("demo-common", [c.name for c in b.cards])
        briefs = os.path.join(self.root, "eng", "briefs")
        with open(os.path.join(briefs, "demo-rules.md"), "w") as f:
            f.write("# Rules for everyone\n\nKind: reference\n")
        with open(os.path.join(briefs, "demo-z9-real.md"), "w") as f:
            f.write("# Brief Z9: real work\n\nModel: Sonnet\n")
        b = self.board()
        names = [c.name for c in b.cards]
        self.assertNotIn("demo-rules", names)
        self.assertIn("demo-z9-real", names)
        self.assertEqual([p for p, _ in b.problems if "rules" in p or "common" in p], [])

    def test_missing_notes_folder_and_projects(self):
        b = self.board()
        x1 = self.card(b, "other-x1-thing")
        self.assertEqual((x1.column, x1.placement_guessed, x1.project), ("Brief written", False, "other"))
        mv = self.card(b, "other-move-things")
        self.assertEqual(mv.project, "other")  # inferred from the department's other briefs
        self.assertTrue(mv.placement_guessed)

    def test_spawn_record_is_exact(self):
        b = self.board()
        c = self.card(b, "demo-i1-spawned")
        self.assertEqual(c.column, "Done")
        self.assertFalse(c.placement_guessed)
        self.assertFalse(c.times_guessed)
        self.assertEqual(c.exit_code, 3)
        self.assertTrue(c.report_file.endswith("odd-name-report.md"))
        self.assertEqual(c.started_at, datetime.fromisoformat("2026-12-18T10:00:00+00:00").timestamp())
        self.assertEqual(c.finished_at, datetime.fromisoformat("2026-12-18T11:00:00+00:00").timestamp())

    def test_live_sessions(self):
        b = self.board(live_sessions=[("h1", None)])
        self.assertEqual(self.card(b, "demo-h1-live").column, "Running")
        b = self.board(live_sessions=[(None, "demo-a1-written")])
        self.assertEqual(self.card(b, "demo-a1-written").column, "Running")
        b = self.board(live_sessions=[("e1", None)])  # a report beats a live session
        self.assertEqual(self.card(b, "demo-e1-done").column, "Done")

    def test_waiting_matching(self):
        b = self.board(waiting_items=[
            item("about demo-a1-written"),
            item("from another department", dept="ops", iid="x2"),
            item("answered", status="answered", iid="x3"),
        ])
        self.assertEqual(self.card(b, "demo-a1-written").column, "Waiting on you")
        self.assertEqual(self.card(b, "demo-a1-written").waiting_item, "2026-12-18-eng-001")
        b = self.board(waiting_items=[item("engineer H1 needs a decision")])
        self.assertEqual(self.card(b, "demo-h1-live").column, "Waiting on you")
        # a brief name must not match as a prefix of a longer name
        b = self.board(waiting_items=[item("see demo-a1-written-v2")])
        self.assertEqual(self.card(b, "demo-a1-written").column, "Brief written")
        # a report beats a waiting item
        b = self.board(waiting_items=[item("about demo-e1-done")])
        self.assertEqual(self.card(b, "demo-e1-done").column, "Done")

    def test_filters_and_ordering(self):
        old = os.path.join(self.root, "eng", "briefs", "demo-a1-written.md")
        new = os.path.join(self.root, "eng", "briefs", "demo-h1-live.md")
        os.utime(old, (1_000_000, 1_000_000))
        os.utime(new, (2_000_000_000, 2_000_000_000))
        b = self.board()
        written = [c.name for c in b.columns()["Brief written"]]
        self.assertLess(written.index("demo-h1-live"), written.index("demo-a1-written"))
        self.assertEqual({c.department for c in b.filtered(department="ops")}, {"ops"})
        self.assertEqual({c.project for c in b.filtered(project="other")}, {"other"})
        self.assertEqual(b.filtered(project="nope"), [])
        d = b.to_dict(project="other")
        self.assertEqual(d["total"], 2)
        self.assertEqual([c["name"] for c in d["columns"]], list(kanban.COLUMNS))
        self.assertEqual(d["projects"], ["demo", "other"])

    def test_to_dict_is_json_ready(self):
        b = self.board(repos=["/fake/repo"], waiting_items=[item("demo-d1-waiting")])
        text = json.dumps(b.to_dict())
        d = json.loads(text)
        self.assertEqual(sum(c["count"] for c in d["columns"]), d["total"])
        self.assertTrue(all(isinstance(p["path"], str) for p in d["problems"]))

    def test_missing_root_and_no_briefs(self):
        b = kanban.read_board(os.path.join(self.tmp, "nope"))
        self.assertEqual(b.cards, [])
        self.assertEqual(len(b.problems), 1)
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(os.path.join(empty, "dept", "notes"))
        self.assertEqual(kanban.read_board(empty).cards, [])

    def test_read_only(self):
        def snapshot():
            out = {}
            for d, _, fs in os.walk(self.root):
                for f in fs:
                    p = os.path.join(d, f)
                    out[p] = (os.stat(p).st_mtime_ns, os.stat(p).st_size)
            return out
        before = snapshot()
        self.board(repos=["/fake/repo"])
        self.assertEqual(before, snapshot())


if __name__ == "__main__":
    unittest.main()
