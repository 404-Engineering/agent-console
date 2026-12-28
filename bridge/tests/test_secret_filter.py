"""The one shared secret filter (X1F merged X1's transcript patterns into it). Fake secrets only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import unittest

from console_bridge import alerts, journal, search
from console_bridge.secret_filter import filter_push_text, filter_secret_lines, looks_secret

FAKE_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE"

# Every shape the normal filter must catch.
SECRET = [
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "-----BEGIN PGP PRIVATE KEY BLOCK-----",
    "-----BEGIN EC PRIVATE KEY-----",
    "-----BEGIN OPENSSH KEY-----",
    "key " + FAKE_KEY,
    "tskey-auth-FAKEFAKE1234",
    "glpat-FAKEFAKEFAKEFAKE",
    "ghp_FAKEFAKEFAKE1234",
    "gho_FAKEFAKEFAKE1234",
    "github_pat_FAKE_FAKEFAKE1234",
    "xoxb-fake-fake",
    "AKIAFAKEFAKEFAKE1234",
    "ASIAFAKEFAKEFAKE1234",
    "AIzaFAKEFAKEFAKEFAKEFAKE12",
    "OPENAI_KEY=sk-FAKEFAKEFAKEFAKEFAKE12",
    "sk-proj-FAKEFAKEFAKEFAKE1234",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FAKESIG",
    "Authorization: Bearer FAKEFAKEFAKEFAKEFAKE12",
    "authorization: bearer fake.fake-fake_fake.1234",
    "https://user:fakepass@example.com/x",
    "postgres://app:fakepw@db.example.com:5432/x",
    "password: hunter2fake",
    "PASSWORD=hunter2fake",
    'passwd = "hunter2fake"',
    "api_key: fakefake99",
    "API-KEY=fakefake99",
    "client_secret='fakefake99'",
    "refresh_token=fakefake99",
    "secret = fakefake99",
    "aws_secret_access_key = fakefake99",
    "DB_PASSWORD=hunter2fake",
    "export MY_API_KEY=fakefake99",
    '{"password": "hunter2fake"}',
    "APCA-API-KEY-ID: PKFAKEFAKEFAKE",
    "APCA-API-SECRET-KEY FAKEFAKEFAKEFAKE",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd",
]

# Ordinary text that must pass at normal strength.
CLEAN = [
    "",
    "plain words about the bridge and the herdr panes",
    "agent-console-j1-journal-2026-12-18 report",
    "com.example.sensitive-morning",
    "11111111-2222-3333-4444-555555555555",
    "see secret_filter.py and looks_secret()",
    "the password field is empty",
    "password: short",
    "set the secret: later",
    "ssh://git@gitlab.example.com:22/group/repo.git",
    "https://example.com/path?q=1",
    "coordinator-push.sh sends the push",
    "Bearer tokens are refused",
    "sk-ant is a prefix we filter",   # skipped below: the bare prefix is caught on purpose
    "a sketch of skills",
    "eyJ alone is not a JWT",
]


class NormalStrength(unittest.TestCase):
    def test_secret_shapes_caught(self):
        for s in SECRET:
            self.assertTrue(looks_secret(s), s)

    def test_clean_text_passes(self):
        for s in CLEAN:
            if "sk-ant" in s:
                continue    # the bare prefix is deliberately caught (see test below)
            self.assertFalse(looks_secret(s), s)

    def test_bare_known_prefixes_still_caught(self):
        for s in ("sk-ant", "tskey", "glpat"):
            self.assertTrue(looks_secret("mentions " + s), s)

    def test_none_and_empty(self):
        self.assertFalse(looks_secret(None))
        self.assertFalse(looks_secret(""))

    def test_filter_secret_lines(self):
        md = "ok line\npassword=hunter2fake\nfine again\nBearer FAKEFAKEFAKEFAKEFAKE12"
        self.assertEqual(filter_secret_lines(md), "ok line\nfine again")


class StrictStrength(unittest.TestCase):
    def test_strict_catches_slugs_too(self):
        slug = "agent-console-j1-journal-2026-12-18-report"
        self.assertFalse(looks_secret(slug))
        self.assertTrue(looks_secret(slug, strict=True))

    def test_strict_includes_new_patterns(self):
        for s in SECRET:
            self.assertTrue(looks_secret(s, strict=True), s)

    def test_push_text(self):
        self.assertEqual(filter_push_text("password=hunter2fake"), "")
        self.assertEqual(filter_push_text("engineer finished"), "engineer finished")


class OneFilter(unittest.TestCase):
    def test_every_caller_uses_the_shared_filter(self):
        # alerts and journal re-export it; search wraps it with no private patterns.
        self.assertIs(alerts.looks_secret, looks_secret)
        self.assertIs(journal.looks_secret, looks_secret)
        self.assertFalse(hasattr(search, "EXTRA_SECRET_PATTERNS"))
        for s in SECRET:
            self.assertTrue(search.looks_secret(s), s)
        for s in CLEAN:
            self.assertEqual(search.looks_secret(s), looks_secret(s), s)


if __name__ == "__main__":
    unittest.main()
