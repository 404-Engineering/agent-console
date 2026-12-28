import tests  # noqa: F401  (FX0 tripwire; must be first)
"""RW1: every GET /v1/waiting item carries `free_text` (default false; junk is false)."""
import unittest

from console_bridge import api
from console_bridge.readers import waiting as reader


def item_text(extra_line=None):
    lines = ["---", "id: rw1-001", "status: open", "kind: decision", "from: workshop",
             "created: 2026-12-19T09:00", "options: [A, B]"]
    if extra_line is not None:
        lines.append(extra_line)
    return "\n".join(lines + ["---", "Pick one or type it.", ""])


def waiting_free_text(extra_line=None):
    return api.waiting_json(reader.parse_item(item_text(extra_line)))["free_text"]


class FreeTextFieldTests(unittest.TestCase):
    def test_true_shows_true(self):
        self.assertIs(waiting_free_text("free_text: true"), True)

    def test_capitalised_true_shows_true(self):
        self.assertIs(waiting_free_text("free_text: True"), True)

    def test_absent_shows_false(self):
        self.assertIs(waiting_free_text(None), False)

    def test_false_shows_false(self):
        self.assertIs(waiting_free_text("free_text: false"), False)

    def test_junk_shows_false(self):
        self.assertIs(waiting_free_text("free_text: maybe"), False)
        self.assertIs(waiting_free_text("free_text: [true]"), False)

    def test_every_item_carries_the_key(self):
        d = api.waiting_json(reader.parse_item(item_text(None)))
        self.assertIn("free_text", d)
        self.assertIn("recommended", d)      # the W3 fields are still there
        self.assertIn("seen_at", d)


if __name__ == "__main__":
    unittest.main()
