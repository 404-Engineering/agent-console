import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import tempfile
import unittest

from console_bridge.readers import waiting as w

GOOD = """---
id: 2026-12-16-workshop-001
status: open            # open | answered | withdrawn
kind: decision          # question | decision | approval | fyi
from: workshop       # department
session: mac/term_abc   # optional
created: 2026-12-16T14:05
options: [A, B]         # optional
answer:                 # filled by the app
answered_at:
answered_by:            # device
---
The question in plain words.

Second paragraph.
"""


def item(id_, created, status="open", extra=""):
    return ("---\nid: %s\nstatus: %s\nkind: question\nfrom: research\ncreated: %s\n%s---\nBody %s\n"
            % (id_, status, created, extra, id_))


class FrontMatterTests(unittest.TestCase):
    def test_good_item(self):
        it = w.parse_item(GOOD)
        self.assertEqual(it.id, "2026-12-16-workshop-001")
        self.assertEqual(it.options, ("A", "B"))
        self.assertEqual(it.kind, "decision")
        self.assertEqual(it.from_dept, "workshop")
        self.assertEqual(it.session, "mac/term_abc")
        self.assertIsNone(it.answer)
        self.assertEqual(it.created.hour, 14)
        self.assertEqual(it.body, "The question in plain words.\n\nSecond paragraph.")

    def test_value_forms(self):
        meta, body = w.parse_front_matter("---\n# note\n\na: x # c\nb: [ ]\nc: 'q: r'\nd: a#b\n---\nhi")
        self.assertEqual(meta, {"a": "x", "b": [], "c": "q: r", "d": "a#b"})
        self.assertEqual(body, "hi")

    def test_unknown_keys_kept(self):
        it = w.parse_item(item("x", "2026-12-16T10:00", extra="tags: [a, b]\n"))
        self.assertEqual(it.extra, {"tags": ["a", "b"]})

    def test_malformed(self):
        bad = {
            "no front matter": "hello",
            "unclosed": "---\nid: a\n",
            "indented": "---\n id: a\n---\n",
            "no colon": "---\nid a\n---\n",
            "bad key": "---\nID: a\n---\n",
            "duplicate key": "---\nid: a\nid: b\n---\n",
            "open list": "---\nid: a\noptions: [A, B\n---\n",
            "nested list": "---\nid: a\noptions: [[A], B]\n---\n",
            "empty list item": "---\nid: a\noptions: [A,,B]\n---\n",
            "bad status": item("a", "2026-12-16T10:00", status="done"),
            "bad kind": item("a", "2026-12-16T10:00").replace("question", "chat"),
            "bad date": item("a", "yesterday"),
            "missing id": item("", "2026-12-16T10:00"),
            "missing from": item("a", "2026-12-16T10:00").replace("from: research\n", ""),
            "scalar options": item("a", "2026-12-16T10:00", extra="options: A\n"),
            "empty file": "",
        }
        for name, text in bad.items():
            with self.subTest(name):
                with self.assertRaises(w.WaitingParseError):
                    w.parse_item(text)


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def put(self, name, text, mode="w"):
        with open(os.path.join(self.tmp.name, name), mode) as f:
            f.write(text)

    def test_open_newest_first_and_problems(self):
        self.put("a.md", item("a", "2026-12-15T09:00"))
        self.put("b.md", item("b", "2026-12-17T09:00"))
        self.put("c.md", item("c", "2026-12-16T09:00", status="answered"))
        self.put("d.md", item("d", "2026-12-16T09:00", status="withdrawn"))
        self.put("broken.md", "no front matter")
        self.put("notes.txt", "ignored")
        self.put("bin.md", b"\xff\xfe\x00", mode="wb")
        items, problems = w.read_waiting(self.tmp.name)
        self.assertEqual([i.id for i in items], ["b", "a"])
        self.assertEqual(sorted(p[0] for p in problems), ["bin.md", "broken.md"])

    def test_duplicate_id_reported(self):
        self.put("a.md", item("same", "2026-12-15T09:00"))
        self.put("b.md", item("same", "2026-12-16T09:00"))
        items, problems = w.read_waiting(self.tmp.name)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(problems), 1)

    def test_mixed_naive_and_aware_dates_sort(self):
        self.put("a.md", item("a", "2026-12-15T09:00"))
        self.put("b.md", item("b", "2026-12-16T09:00+00:00"))
        items, _ = w.read_waiting(self.tmp.name)
        self.assertEqual([i.id for i in items], ["b", "a"])

    def test_missing_folder(self):
        self.assertEqual(w.read_waiting(os.path.join(self.tmp.name, "nope")), ([], []))

    def test_empty_folder(self):
        self.assertEqual(w.read_waiting(self.tmp.name), ([], []))


if __name__ == "__main__":
    unittest.main()
