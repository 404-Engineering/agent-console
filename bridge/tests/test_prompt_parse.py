import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import unittest

from console_bridge import prompt_parse as pp

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "herdr")


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


class PermissionPromptTests(unittest.TestCase):
    def test_bash_permission_boxed(self):
        card = pp.parse_prompt(load("permission_bash.txt"))
        self.assertIsNotNone(card)
        self.assertEqual(card.kind, pp.PERMISSION)
        self.assertEqual(card.title, "Bash command")
        self.assertIn("rm -rf /tmp/example-build", card.text)
        self.assertIn("Do you want to proceed?", card.text)
        self.assertEqual([o["key"] for o in card.options], ["1", "2", "3"])
        self.assertEqual(card.options[0]["label"], "Yes")
        self.assertTrue(card.options[0]["selected"])
        self.assertFalse(card.options[1]["selected"])
        self.assertTrue(card.options[2]["label"].startswith("No"))
        self.assertNotIn("╭", card.text)
        self.assertNotIn("I'll clean up", card.text)   # not part of the prompt

    def test_edit_permission_plain(self):
        card = pp.parse_prompt(load("permission_edit_plain.txt"))
        self.assertEqual(card.kind, pp.PERMISSION)
        self.assertEqual(card.title, "Edit file")
        self.assertEqual(len(card.options), 3)
        self.assertIn("src/app.py", card.text)

    def test_hash_is_64_hex_and_stable(self):
        a = pp.parse_prompt(load("permission_bash.txt"))
        b = pp.parse_prompt(load("permission_bash.txt"))
        self.assertEqual(a.prompt_hash, b.prompt_hash)
        self.assertRegex(a.prompt_hash, r"^[0-9a-f]{64}$")

    def test_hash_ignores_cursor_position(self):
        a = pp.parse_prompt(load("permission_bash.txt"))
        b = pp.parse_prompt(load("permission_bash_cursor_moved.txt"))
        self.assertEqual(a.prompt_hash, b.prompt_hash)
        self.assertTrue(b.options[1]["selected"])

    def test_hash_changes_with_command(self):
        a = pp.parse_prompt(load("permission_bash.txt"))
        b = pp.parse_prompt(load("permission_bash_other_command.txt"))
        self.assertNotEqual(a.prompt_hash, b.prompt_hash)

    def test_ansi_is_stripped(self):
        raw = "\x1b[1mBash command\x1b[0m\n  ls\n\n Do you want to proceed?\n \x1b[36m❯ 1. Yes\x1b[0m\n   2. No\n"
        card = pp.parse_prompt(raw)
        self.assertEqual(card.kind, pp.PERMISSION)
        self.assertNotIn("\x1b", card.text)

    def test_to_dict(self):
        d = pp.parse_prompt(load("permission_bash.txt")).to_dict()
        self.assertEqual(set(d), {"kind", "title", "text", "options", "prompt_hash"})


class QuestionPromptTests(unittest.TestCase):
    def test_menu_question(self):
        card = pp.parse_prompt(load("question_menu.txt"))
        self.assertEqual(card.kind, pp.QUESTION)
        self.assertEqual(card.title, "Approach")
        self.assertEqual([o["key"] for o in card.options], ["1", "2", "3"])
        self.assertIn("Which approach do you want", card.text)
        self.assertIn("Esc to cancel", card.text)

    def test_yes_no_question_without_numbers(self):
        card = pp.parse_prompt(load("question_yesno.txt"))
        self.assertEqual(card.kind, pp.QUESTION)
        self.assertEqual(card.options, [])
        self.assertIn("Continue with the migration?", card.text)

    def test_classify(self):
        self.assertEqual(pp.classify(load("permission_bash.txt")), pp.PERMISSION)
        self.assertEqual(pp.classify(load("question_menu.txt")), pp.QUESTION)
        self.assertIsNone(pp.classify(load("idle_plain.txt")))

    def test_unparseable_returns_none(self):
        self.assertIsNone(pp.parse_prompt(""))
        self.assertIsNone(pp.parse_prompt("just some output\nmore output\n"))


class EndsInQuestionTests(unittest.TestCase):
    def test_idle_question_true(self):
        self.assertTrue(pp.ends_in_question(load("idle_question.txt")))

    def test_idle_plain_false(self):
        self.assertFalse(pp.ends_in_question(load("idle_plain.txt")))

    def test_working_output_false(self):
        self.assertFalse(pp.ends_in_question(load("working_output.txt")))

    def test_yes_no_marker_true(self):
        self.assertTrue(pp.ends_in_question(load("question_yesno.txt")))

    def test_menu_true(self):
        self.assertTrue(pp.ends_in_question(load("question_menu.txt")))

    def test_question_mark_in_middle_does_not_count(self):
        text = "Is this right? I think so.\n\n────────\n❯ \n────────\n  ? for shortcuts\n"
        self.assertFalse(pp.ends_in_question(text))

    def test_closing_quote_after_question_mark(self):
        self.assertTrue(pp.ends_in_question('● Shall I use the name "foo"?\n'))

    def test_empty(self):
        self.assertFalse(pp.ends_in_question(""))


if __name__ == "__main__":
    unittest.main()
