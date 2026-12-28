"""FX3 / SR1 F8: gaps in the secret filter and outputs that skipped it. Fake secrets only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge import alerts, api, search
from console_bridge.model import Session
from console_bridge.prompt_parse import HIDDEN
from console_bridge.readers.kanban import BriefCard
from console_bridge.secret_filter import (looks_secret, looks_secret_by_name,
                                          secret_line_flags)

FAKE_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE"


class PlainTokenRule(unittest.TestCase):
    def test_plain_token_with_credential_value_caught(self):
        for t in ("token: abcdef123456789012",
                  '"token": "abcdef123456789012"',
                  "token=FAKE1234fake5678",
                  "bot_token = Ab3dEfGhIjKlMn",
                  "ID-Token: FAKEfake12345678"):
            self.assertTrue(looks_secret(t), t)
            self.assertTrue(looks_secret_by_name(t), t)

    def test_code_with_token_stays_visible(self):
        for t in ("token = response.json()",
                  "token = get_token()",
                  'token = os.environ["GITLAB_TOKEN"]',
                  "token = self.tokens[0]",
                  "max_tokens: 4096",
                  "tokenizer = abcdef123456789012",
                  "token: none",
                  "token = abcdefghijklmnop",      # no digit: a word, not a credential
                  "Count every token in the prompt."):
            self.assertFalse(looks_secret(t), t)


class PercentDecoding(unittest.TestCase):
    def test_url_encoded_assignments_caught(self):
        for t in ("password%3Dhunter2xyz",
                  "?q=1&api_key%22%3A%22FAKEfake1234",
                  "x=password%253Dhunter2xyz",          # encoded twice
                  "token%3Aabcdef123456789012"):
            self.assertTrue(looks_secret(t), t)

    def test_plain_urls_with_escapes_stay(self):
        for t in ("see https://example.com/a%20b?x=1",
                  "100% done, 50%off"):
            self.assertFalse(looks_secret(t), t)


class BrokerKeyId(unittest.TestCase):
    def test_bare_key_id_caught(self):
        self.assertTrue(looks_secret("key id PKFAKE0123456789ABCD here"))
        self.assertTrue(looks_secret("AKFAKE0123456789ABCD"))

    def test_uppercase_words_without_digits_stay(self):
        self.assertFalse(looks_secret("PKABCDEFGHIJKLMNOPQR"))
        self.assertFalse(looks_secret("PK0123"))


class WrappedLines(unittest.TestCase):
    def test_key_wrapped_across_two_lines_hidden(self):
        # Each half is below every length rule; joined they are an sk- key.
        key = "sk-" + "FAKEfake12345678FAKEfake"
        lines = ["it is " + key[:12], key[12:], "a normal line", "and another"]
        self.assertFalse(looks_secret(lines[0]) or looks_secret(lines[1]))
        self.assertEqual(secret_line_flags(lines), [True, True, False, False])

    def test_base64_wrapped_under_40_hidden(self):
        lines = ["QUJDREVGR0hJSktMTU5PUFFSU1RVVldY",
                 "WVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2"]
        self.assertEqual(secret_line_flags(lines), [True, True])

    def test_second_half_of_a_recognised_key_hidden(self):
        lines = ["key " + FAKE_KEY[:20], "FAKEfake1234FAKE", "fine"]
        self.assertEqual(secret_line_flags(lines), [True, True, False])

    def test_normal_neighbours_of_a_secret_line_stay(self):
        self.assertEqual(secret_line_flags(["key is " + FAKE_KEY, "line three"]),
                         [True, False])
        self.assertEqual(secret_line_flags(["password=hunter2xyz", "Then we continue"]),
                         [True, False])
        self.assertEqual(secret_line_flags(["key below", "sk-ant-FAKE"]), [False, True])
        self.assertEqual(secret_line_flags(["The configuration", "parameters are listed"]),
                         [False, False])

    def test_search_filters_use_the_join(self):
        key = "sk-" + "FAKEfake12345678FAKEfake"
        text = "before\nit is " + key[:12] + "\n" + key[12:] + "\nafter"
        self.assertEqual(search.hide_secret_lines(text),
                         "before\n%s\n%s\nafter" % (search.HIDDEN_LINE, search.HIDDEN_LINE))
        kept, dropped = search.drop_secret_lines(text)
        self.assertEqual((kept, dropped), ("before\nafter", 2))
        self.assertNotIn("FAKEfake", kept)


class OutputsMasked(unittest.TestCase):
    def test_terminal_title_masked_in_state(self):
        s = Session(server_id="linux", terminal_id="t1",
                    terminal_title="deploy " + FAKE_KEY)
        d = s.to_dict()
        self.assertNotIn("sk-ant", d["terminal_title"])
        self.assertIn(HIDDEN, d["terminal_title"])
        self.assertIn("deploy", d["terminal_title"])
        self.assertEqual(Session(server_id="linux", terminal_id="t2",
                                 terminal_title="vim notes.md").to_dict()["terminal_title"],
                         "vim notes.md")
        self.assertIsNone(Session(server_id="linux", terminal_id="t3").to_dict()["terminal_title"])

    def test_kanban_card_title_masked(self):
        card = BriefCard(id="eng/x", name="x", title="Rotate password=hunter2fakeX now",
                         department="eng", project=None, model=None, engineer=None,
                         brief_path="/tmp/x.md")
        d = card.to_dict()
        self.assertNotIn("hunter2fakeX", d["title"])
        self.assertIn("Rotate", d["title"])
        card.title = "Brief E1: herdr observer"
        self.assertEqual(card.to_dict()["title"], "Brief E1: herdr observer")

    def test_alert_text_masked_in_api_but_raw_in_state(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "alerts.json")
            store = alerts.AlertStore(path)
            a, _ = store.open("linux", "job_failed", "nightly", alerts.NORMAL, 1000.0,
                           text="nightly failed: token=FAKE1234fake5678")
            out = api.alert_json(a)
            self.assertNotIn("FAKE1234fake5678", out["text"])
            self.assertIn("nightly failed", out["text"])
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["alerts"][0]["text"], "nightly failed: token=FAKE1234fake5678")
            self.assertEqual(alerts.AlertStore(path).get(a.key).text,
                             "nightly failed: token=FAKE1234fake5678")


if __name__ == "__main__":
    unittest.main()
