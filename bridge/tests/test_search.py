import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import shutil
import stat
import tempfile
import unittest

from console_bridge import search as sx
from console_bridge.audit import AuditError, AuditLog
from console_bridge.readers.departments import parse_departments

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "search")
MIXED = os.path.join(FIXTURES, "session-mixed.jsonl")
MIXED_SID = "11111111-2222-3333-4444-555555555555"
FAKE_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE"
DAY = 86400.0
NOW = 1797552000.0  # 2026-12-18T00:00:00Z

DEPTS = parse_departments({"departments": [
    {"id": "workshop", "name": "Workshop", "folder": "agents/workshop",
     "server_id": "linux", "workspaces": ["workshop"]},
    {"id": "intake", "name": "Intake", "folder": "agents/intake",
     "server_id": "linux", "workspaces": ["intake"]},
]})


def slurp(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def iso(ts):
    return sx._iso(ts)


def msg(role, text, ts, cwd="/home/example/agents/workshop", **kw):
    d = {"type": role, "timestamp": iso(ts), "cwd": cwd,
         "message": {"role": role, "content": [{"type": "text", "text": text}]
                     if role == "assistant" else text}}
    d.update(kw)
    return json.dumps(d) + "\n"


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


class RecordingAudit:
    def __init__(self):
        self.records = []

    def append(self, rec):
        self.records.append(dict(rec))
        return rec


class FailingAudit:
    def append(self, rec):
        raise AuditError("disk full")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="x1-search-")
        self.root = os.path.join(self.tmp, "projects")
        self.proj = os.path.join(self.root, "-home-example-agents-workshop")
        os.makedirs(self.proj)
        self.sdir = os.path.join(self.tmp, "state", "search")
        self.clock = Clock()
        self.audit = RecordingAudit()
        self.idx = self.make_index()

    def tearDown(self):
        self.idx.close()
        shutil.rmtree(self.tmp)

    def make_index(self, **kw):
        args = dict(root=self.root, search_dir=self.sdir, departments=DEPTS, now=self.clock,
                    audit_log=self.audit, server="linux")
        args.update(kw)
        return sx.SearchIndex(**args)

    def write(self, name, data, mode="w", proj=None):
        path = os.path.join(proj or self.proj, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding="utf-8") as fh:
            fh.write(data)
        return path

    def q(self, query, **kw):
        kw.setdefault("device", "test-mac")
        return self.idx.search(query, **kw)

    def count(self, query, **kw):
        r = self.q(query, **kw)
        return r["total"] + r["hidden"]


class TestExtraction(Base):
    def setUp(self):
        super().setUp()
        shutil.copy(MIXED, os.path.join(self.proj, MIXED_SID + ".jsonl"))
        self.idx.update()

    def test_fts5_available(self):
        self.assertTrue(sx.fts5_available())

    def test_only_user_and_assistant_text(self):
        for word in ("alphaword", "betaword", "gammaword", "deltaword"):
            self.assertEqual(self.count(word), 1, word)
        for word in ("thinkword", "toolinputword", "toolresultword", "metaword", "reminderword",
                     "stdoutword", "attachword", "systemword", "apierrorword", "zebraqueue",
                     "notjsonword"):
            self.assertEqual(self.count(word), 0, word)

    def test_tool_output_secret_never_indexed(self):
        conn = self.idx._db()
        n = conn.execute("SELECT count(*) FROM messages WHERE text LIKE '%toolresultword%'"
                         ).fetchone()[0]
        self.assertEqual(n, 0)
        self.assertEqual(self.idx.stats()["rows"], 4)

    def test_department_from_cwd(self):
        r = self.q("alphaword")
        self.assertEqual(r["hits"][0]["department"], "workshop")
        self.assertEqual(r["hits"][0]["session_id"], MIXED_SID)
        self.assertEqual(r["hits"][0]["role"], "user")
        self.assertEqual(r["hits"][0]["time"], "2026-12-10T10:00:00Z")
        self.assertEqual(r["hits"][0]["server"], "linux")

    def test_secret_line_dropped_at_index_time(self):
        # X1F: the key line never enters the index; the rest of the message stays searchable.
        r = self.q("deltaword")
        self.assertEqual(r["hidden"], 0)
        self.assertEqual(r["total"], 1)
        self.assertNotIn("sk-ant", r["hits"][0]["snippet"])
        self.assertIn("line three", r["hits"][0]["snippet"])
        self.idx.close()
        self.assertNotIn(b"FAKEFAKE", slurp(os.path.join(self.sdir, "index.db"), "rb"))

    def test_hit_fields_only_snippet(self):
        hit = self.q("betaword")["hits"][0]
        self.assertEqual(set(hit), {"session_id", "department", "time", "ts", "role",
                                    "subagent", "agent_id", "snippet", "server"})
        self.assertIn("betaword", hit["snippet"])


class TestIncremental(Base):
    def test_append_reads_only_new_bytes(self):
        p = self.write("s1.jsonl", msg("user", "first oneword", NOW - DAY))
        st = self.idx.update()
        self.assertEqual(st["rows_added"], 1)
        self.write("s1.jsonl", msg("assistant", "second twoword", NOW - DAY + 5), mode="a")
        st = self.idx.update()
        self.assertEqual(st["rows_added"], 1)
        self.assertEqual(st["reindexed"], 0)
        self.assertEqual(self.idx.stats()["rows"], 2)
        st = self.idx.update()   # nothing changed: file not read
        self.assertEqual(st["files_read"], 0)
        offset = self.idx._db().execute("SELECT offset FROM files WHERE path=?", (p,)).fetchone()[0]
        self.assertEqual(offset, os.path.getsize(p))

    def test_partial_last_line_waits(self):
        full = msg("user", "partial pieceword", NOW - DAY)
        self.write("s1.jsonl", msg("user", "whole wholeword", NOW - DAY))
        self.write("s1.jsonl", full[:25], mode="a")
        self.idx.update()
        self.assertEqual(self.count("pieceword"), 0)
        self.assertEqual(self.count("wholeword"), 1)
        self.write("s1.jsonl", full[25:], mode="a")
        self.idx.update()
        self.assertEqual(self.count("pieceword"), 1)
        self.assertEqual(self.count("wholeword"), 1)

    def test_truncation_reindexes(self):
        self.write("s1.jsonl", msg("user", "old oldword", NOW - DAY)
                   + msg("user", "more moreword", NOW - DAY))
        self.idx.update()
        self.write("s1.jsonl", msg("user", "new newword", NOW - DAY))  # shorter rewrite
        st = self.idx.update()
        self.assertEqual(st["reindexed"], 1)
        self.assertEqual(self.count("oldword"), 0)
        self.assertEqual(self.count("moreword"), 0)
        self.assertEqual(self.count("newword"), 1)

    def test_replacement_same_size_longer_reindexes(self):
        self.write("s1.jsonl", msg("user", "aaaa firstword", NOW - DAY))
        self.idx.update()
        # replaced in place with different, longer content (same inode, head changes)
        self.write("s1.jsonl", msg("user", "bbbb otherword", NOW - DAY)
                   + msg("user", "cccc thirdword", NOW - DAY))
        st = self.idx.update()
        self.assertEqual(st["reindexed"], 1)
        self.assertEqual(self.count("firstword"), 0)
        self.assertEqual(self.count("otherword"), 1)

    def test_replacement_new_inode_reindexes(self):
        p = self.write("s1.jsonl", msg("user", "aaaa firstword", NOW - DAY))
        self.idx.update()
        tmp = self.write("s1.tmp", msg("user", "zzzz replacedword", NOW - DAY)
                         + msg("user", "more filler", NOW - DAY))
        os.replace(tmp, p)
        self.idx.update()
        self.assertEqual(self.count("firstword"), 0)
        self.assertEqual(self.count("replacedword"), 1)

    def test_subagent_files(self):
        self.write("s1.jsonl", msg("user", "parent parentword", NOW - DAY))
        self.write(os.path.join("s1", "subagents", "agent-abc123.jsonl"),
                   msg("user", "sub task subword", NOW - DAY, isSidechain=True)
                   + msg("assistant", "sub answer subanswerword", NOW - DAY + 1,
                         isSidechain=True))
        self.idx.update()
        hit = self.q("subword")["hits"][0]
        self.assertTrue(hit["subagent"])
        self.assertEqual(hit["agent_id"], "abc123")
        self.assertEqual(hit["session_id"], "s1")
        self.assertEqual(self.count("subword", filters={"subagents": False}), 0)
        self.assertEqual(self.count("parentword", filters={"session": "s1"}), 1)
        self.assertFalse(self.q("parentword")["hits"][0]["subagent"])

    def test_vanished_transcript_rows_dropped(self):
        p = self.write("s1.jsonl", msg("user", "gone goneword", NOW - DAY))
        self.idx.update()
        os.unlink(p)   # test's own temp file
        st = self.idx.update()
        self.assertEqual(st["files_dropped"], 1)
        self.assertEqual(self.count("goneword"), 0)


class TestRetentionAndRebuild(Base):
    def test_retention_drops_old_rows_keeps_transcript(self):
        p = self.write("s1.jsonl", msg("user", "ancient ancientword", NOW - 100 * DAY)
                       + msg("user", "recent recentword", NOW - 10 * DAY))
        before = slurp(p, "rb")
        self.idx.update()
        self.assertEqual(self.count("ancientword"), 0)
        self.assertEqual(self.count("recentword"), 1)
        self.clock.t = NOW + 85 * DAY    # recent row is now 95 days old
        st = self.idx.update()
        self.assertEqual(st["rows_dropped"], 1)
        self.assertEqual(self.count("recentword"), 0)
        self.assertEqual(slurp(p, "rb"), before)

    def test_retention_configurable(self):
        idx = self.make_index(retention_days=5)
        self.write("s1.jsonl", msg("user", "week weekword", NOW - 7 * DAY))
        idx.update()
        self.assertEqual(idx.stats()["rows"], 0)
        idx.close()

    def test_rebuild_after_db_deleted(self):
        self.write("s1.jsonl", msg("user", "keep keepword", NOW - DAY))
        self.idx.update()
        self.idx.close()
        os.unlink(os.path.join(self.sdir, "index.db"))   # test's own temp db
        self.idx = self.make_index()
        self.idx.update()
        self.assertEqual(self.count("keepword"), 1)

    def test_rebuild_when_db_deleted_while_open(self):
        self.write("s1.jsonl", msg("user", "keep keepword", NOW - DAY))
        self.idx.update()
        os.unlink(os.path.join(self.sdir, "index.db"))   # test's own temp db
        self.idx.update()
        self.assertEqual(self.count("keepword"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.sdir, "index.db")))

    def test_rebuild_when_corrupt(self):
        self.write("s1.jsonl", msg("user", "keep keepword", NOW - DAY))
        self.idx.update()
        self.idx.close()
        with open(os.path.join(self.sdir, "index.db"), "wb") as fh:
            fh.write(b"this is not a sqlite database at all" * 200)
        self.idx = self.make_index()
        self.idx.update()
        self.assertEqual(self.count("keepword"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.sdir, "index.db.corrupt")))
        self.assertIn("rebuilding", self.idx.last_problem)

    def make_format1_index(self):
        """An index as X1 (format 1) left it: raw text, secret line included."""
        self.write("s1.jsonl", msg("user", "keep keepword\nkey " + FAKE_KEY, NOW - DAY))
        self.idx.update()
        conn = self.idx._db()
        conn.execute("BEGIN")
        conn.execute("UPDATE messages SET text = text || ?", ("\nkey " + FAKE_KEY,))
        conn.execute("COMMIT")
        conn.execute("PRAGMA user_version=1")
        self.idx.close()
        self.assertIn(b"FAKEFAKE", slurp(os.path.join(self.sdir, "index.db"), "rb"))

    def test_old_format_rebuilt_in_place(self):
        self.assertEqual(sx.SCHEMA_VERSION, 3)                # FX4 bumped it from 2
        self.make_format1_index()
        self.idx = self.make_index()
        before = self.idx.rebuilds
        stats = self.idx.update()
        self.assertEqual(self.idx.rebuilds, before + 1)
        self.assertEqual(stats["files_read"], 1)            # re-read from the transcript
        self.assertEqual(stats["secret_lines_dropped"], 1)
        self.assertIn("format 1", self.idx.last_problem)
        self.assertEqual(self.count("keepword"), 1)
        self.assertEqual(self.q("keepword")["hidden"], 0)
        self.assertEqual(self.idx._db().execute("PRAGMA user_version").fetchone()[0],
                         sx.SCHEMA_VERSION)
        self.idx.close()
        self.assertFalse(os.path.exists(os.path.join(self.sdir, "index.db.corrupt")))
        self.assertNotIn(b"FAKEFAKE", slurp(os.path.join(self.sdir, "index.db"), "rb"))
        self.idx = self.make_index()                        # current format now: not rebuilt again
        self.assertEqual(self.idx.update()["files_read"], 0)

    def test_unknown_future_format_set_aside(self):
        self.write("s1.jsonl", msg("user", "keep keepword", NOW - DAY))
        self.idx.update()
        self.idx._db().execute("PRAGMA user_version=99")
        self.idx.close()
        self.idx = self.make_index()
        self.idx.update()
        self.assertEqual(self.count("keepword"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.sdir, "index.db.corrupt")))

    def test_permissions(self):
        self.write("s1.jsonl", msg("user", "perm permword", NOW - DAY))
        self.idx.update()
        self.q("permword")
        self.assertEqual(stat.S_IMODE(os.stat(self.sdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.sdir, "index.db")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(
            os.stat(os.path.join(self.sdir, "query-counts.json")).st_mode), 0o600)

    def test_permissions_tightened(self):
        os.makedirs(self.sdir, mode=0o755)
        os.chmod(self.sdir, 0o755)
        db = os.path.join(self.sdir, "index.db")
        open(db, "wb").close()
        os.chmod(db, 0o644)
        self.idx.update()
        self.assertEqual(stat.S_IMODE(os.stat(self.sdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(db).st_mode), 0o600)


class TestQuery(Base):
    def setUp(self):
        super().setUp()
        intake = os.path.join(self.root, "-home-example-agents-intake")
        rows = ""
        for i in range(30):
            rows += msg("user" if i % 2 == 0 else "assistant", "pagingword number %d" % i,
                        NOW - DAY + i)
        self.write("eng.jsonl", rows)
        self.write("inb.jsonl", msg("user", "mailword from intake", NOW - 2 * DAY,
                                    cwd="/home/example/agents/intake")
                   + msg("user", "mailword newer", NOW - 3600, cwd="/home/example/agents/intake"),
                   proj=intake)
        self.write("eng2.jsonl", msg("user", "mailword in workshop", NOW - 20 * DAY))
        self.idx.update()

    def test_injection_attempts_are_safe(self):
        attacks = ['"', '""', 'NEAR(', 'pagingword OR', 'AND', '*', 'text:pagingword',
                   '^pagingword', 'pagingword NOT number', '(pagingword', "'; DROP TABLE messages;--",
                   '{text}: x', 'a" OR "b', '-pagingword', 'pagingword*', '\x00', 'NEAR(a b, 2)']
        for a in attacks:
            r = self.q(a)   # never raises
            self.assertIsInstance(r["hits"], list, a)
        # operators are plain words: "pagingword NOT number" means all three words
        self.assertEqual(self.count("pagingword NOT number"), 0)
        self.assertEqual(self.count("pagingword number"), 30)
        self.assertEqual(self.count("text:pagingword"), 0)   # no column filter; word "text" absent
        self.assertEqual(self.count("pagingword*"), 30)       # * is a separator, not a prefix op
        self.assertEqual(self.idx.stats()["rows"], 33)

    def test_build_match_query(self):
        expr, terms = sx.build_match_query('foo "bar" OR baz*')
        self.assertEqual(expr, '"foo" "bar" "OR" "baz"')
        self.assertEqual(sx.build_match_query("  !! ")[0], None)

    def test_empty_query(self):
        r = self.q("   ")
        self.assertEqual(r["hits"], [])
        self.assertEqual(r["total"], 0)

    def test_newest_first_and_paging(self):
        r = self.q("pagingword", limit=10)
        self.assertEqual(r["total"], 30)
        self.assertEqual(len(r["hits"]), 10)
        self.assertIn("number 29", r["hits"][0]["snippet"])
        self.assertEqual(r["next_offset"], 10)
        r3 = self.q("pagingword", limit=10, offset=20)
        self.assertIn("number 9", r3["hits"][0]["snippet"])
        self.assertIsNone(r3["next_offset"])
        times = [h["ts"] for h in self.q("pagingword", limit=50)["hits"]]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_limit_capped(self):
        self.assertEqual(self.q("pagingword", limit=500)["limit"], sx.MAX_LIMIT)

    def test_filters(self):
        self.assertEqual(self.count("mailword", filters={"department": "intake"}), 2)
        self.assertEqual(self.count("mailword", filters={"department": "workshop"}), 1)
        self.assertEqual(self.count("pagingword", filters={"role": "assistant"}), 15)
        self.assertEqual(self.count("mailword", filters={"session": "inb"}), 2)
        self.assertEqual(self.count("mailword", filters={"since": NOW - 2 * DAY - 1}), 2)
        self.assertEqual(self.count("mailword", filters={"since": NOW - 2 * DAY - 1,
                                                         "until": NOW - DAY}), 1)
        self.assertEqual(self.count("mailword", filters={"since": "2026-12-17"}), 1)
        self.assertEqual(self.count("mailword", filters={"until": "2026-12-16"}), 2)

    def test_bad_filters(self):
        for f in ({"bogus": 1}, {"role": "system"}, {"session": "../etc"}, {"since": "soon"},
                  {"subagents": "no"}):
            with self.assertRaises(sx.SearchError, msg=str(f)):
                self.q("mailword", filters=f)
        with self.assertRaises(sx.SearchError):
            self.q("mailword", limit=0)
        with self.assertRaises(sx.SearchError):
            self.q("mailword", offset=-1)

    def test_indexed_at_returned(self):
        self.assertEqual(self.q("mailword")["indexed_at"], "2026-12-18T00:00:00Z")


class TestSecretFilter(Base):
    def update_without_index_filter(self):
        """Index with the filter switched off, as an index built before a pattern was added
        would be; the read-time filter must still hide those rows."""
        orig = sx.looks_secret
        sx.looks_secret = lambda text: False
        try:
            self.idx.update()
        finally:
            sx.looks_secret = orig

    def test_hidden_hits_counted_and_paging_skips_them(self):
        rows = ""
        for i in range(6):
            text = "secretpage %d" % i
            if i % 2:
                text += "\nkey " + FAKE_KEY
            rows += msg("user", text, NOW - DAY + i)
        self.write("s.jsonl", rows)
        self.update_without_index_filter()
        r = self.q("secretpage", limit=2)
        self.assertEqual(r["hidden"], 3)
        self.assertEqual(r["total"], 3)
        self.assertEqual(len(r["hits"]), 2)
        for h in self.q("secretpage")["hits"]:
            self.assertNotIn("sk-ant", h["snippet"])

    def test_various_fake_secrets_hidden(self):
        fakes = [
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            "tskey-auth-FAKEFAKE1234",
            "glpat-FAKEFAKEFAKEFAKE",
            "password: hunter2fake",
            "Authorization: Bearer FAKEFAKEFAKEFAKEFAKE12",
            "https://user:fakepass@example.com/x",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FAKESIG",
            "ghp_FAKEFAKEFAKE1234",
            "AKIAFAKEFAKEFAKE1234",
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd",
        ]
        rows = "".join(msg("assistant", "fakesecret here " + f, NOW - DAY + i)
                       for i, f in enumerate(fakes))
        self.write("s.jsonl", rows)
        self.update_without_index_filter()
        r = self.q("fakesecret")
        self.assertEqual(r["hits"], [])
        self.assertEqual(r["hidden"], len(fakes))

    FAKES_FOR_INDEX = [
        ("-----BEGIN OPENSSH PRIVATE KEY-----", b"OPENSSH PRIVATE"),
        ("key is " + FAKE_KEY, b"FAKEFAKEFAKE"),
        ("password=hunter2fakeX", b"hunter2fakeX"),
        ("Authorization: Bearer FAKEBEARERFAKEBEARER12", b"FAKEBEARER"),
        ("https://user:fakepassX@example.com/x", b"fakepassX"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FAKESIG", b"eyJhbGci"),
        ("APCA-API-SECRET-KEY: FAKEAPCAFAKEAPCA", b"FAKEAPCA"),
        ("ghp_FAKEGHPFAKE1234", b"FAKEGHP"),
    ]

    def test_secret_lines_never_indexed(self):
        rows = "".join(msg("assistant", "indexword %d\n%s\nafter line" % (i, f), NOW - DAY + i)
                       for i, (f, _) in enumerate(self.FAKES_FOR_INDEX))
        rows += msg("user", "only " + FAKE_KEY, NOW - DAY + 50)   # nothing left: no row
        self.write("s.jsonl", rows)
        stats = self.idx.update()
        self.assertEqual(stats["secret_lines_dropped"], len(self.FAKES_FOR_INDEX) + 1)
        self.assertEqual(stats["rows_added"], len(self.FAKES_FOR_INDEX))
        r = self.q("indexword")
        self.assertEqual((r["total"], r["hidden"]), (len(self.FAKES_FOR_INDEX), 0))
        self.assertEqual(self.q("FAKEGHPFAKE1234")["total"], 0)
        self.idx.close()
        raw = slurp(os.path.join(self.sdir, "index.db"), "rb")
        for _, marker in self.FAKES_FOR_INDEX:
            self.assertNotIn(marker, raw)

    def test_snippet_is_filtered_even_if_text_passes(self):
        long = "x " * 400 + "\nsnipword SNIPMARK\n"
        self.write("s.jsonl", msg("user", long, NOW - DAY))
        self.idx.update()
        orig = sx.looks_secret
        calls = []

        def fake(text):
            calls.append(text)
            return "SNIPMARK" in text and len(text) < 300

        sx.looks_secret = fake
        try:
            r = self.q("snipword")
        finally:
            sx.looks_secret = orig
        self.assertEqual(r["hidden"], 1)
        self.assertTrue(any(len(c) < 300 for c in calls))   # the snippet was checked

    def test_snippet_is_short_and_around_match(self):
        text = "\n".join("line %d filler" % i for i in range(50))
        text = text.replace("line 25 filler", "line 25 snipneedle")
        self.write("s.jsonl", msg("assistant", text, NOW - DAY))
        self.idx.update()
        snip = self.q("snipneedle")["hits"][0]["snippet"]
        self.assertIn("snipneedle", snip)
        self.assertLessEqual(len(snip.split("\n")), sx.SNIPPET_LINES)
        self.assertNotIn("line 0 ", snip)
        long = "a " * 600 + "farneedle" + " b" * 600
        self.write("t.jsonl", msg("assistant", long, NOW - DAY))
        self.idx.update()
        snip = self.q("farneedle")["hits"][0]["snippet"]
        self.assertIn("farneedle", snip)
        self.assertLess(len(snip), sx.SNIPPET_LINE_CHARS + 10)


class TestRateAndCounts(Base):
    def test_rate_limit_per_device(self):
        for _ in range(30):
            self.q("anything", device="phone")
        with self.assertRaises(sx.RateLimited) as cm:
            self.q("anything", device="phone")
        self.assertGreater(cm.exception.retry_after, 0)
        self.q("anything", device="ipad")    # other device unaffected
        self.clock.t += 61
        self.q("anything", device="phone")

    def test_counts_per_device_per_day_without_query_text(self):
        self.q("very private query words", device="phone")
        self.q("other", device="phone")
        self.q("other", device="mac")
        self.clock.t += DAY
        self.q("other", device="phone")
        days = self.idx.counter.read()
        self.assertEqual(days["2026-12-18"]["phone"]["searches"], 2)
        self.assertEqual(days["2026-12-18"]["mac"]["searches"], 1)
        self.assertEqual(days["2026-12-19"]["phone"]["searches"], 1)
        raw = slurp(os.path.join(self.sdir, "query-counts.json"))
        self.assertNotIn("private", raw)
        self.assertNotIn("other", raw)

    def test_rate_limited_counted(self):
        for _ in range(31):
            try:
                self.q("x", device="phone")
            except sx.RateLimited:
                pass
        self.assertEqual(self.idx.counter.read()["2026-12-18"]["phone"]["rate_limited"], 1)


class TestOpenTranscript(Base):
    def setUp(self):
        super().setUp()
        shutil.copy(MIXED, os.path.join(self.proj, MIXED_SID + ".jsonl"))
        self.write(os.path.join(MIXED_SID, "subagents", "agent-a1.jsonl"),
                   msg("assistant", "sub says hello", NOW - DAY, isSidechain=True))
        self.idx.update()

    def test_lines_cut_and_audit_written(self):
        out = self.idx.open_transcript(MIXED_SID, "test-mac")
        texts = "\n".join(m["text"] for m in out["messages"])
        self.assertNotIn("sk-ant", texts)
        self.assertIn(sx.HIDDEN_LINE, texts)
        self.assertIn("line one deltaword", texts)
        self.assertIn("line three", texts)
        self.assertNotIn("toolresultword", texts)
        self.assertNotIn("thinkword", texts)
        self.assertEqual(out["hidden_lines"], 1)
        self.assertEqual({m["role"] for m in out["messages"]}, {"user", "assistant"})
        self.assertEqual(out["department"], "workshop")
        self.assertEqual(len(self.audit.records), 1)
        rec = self.audit.records[0]
        self.assertEqual(rec["action"], "transcript_open")
        self.assertEqual(rec["session"], MIXED_SID)
        self.assertEqual(rec["device"], "test-mac")
        self.assertEqual(rec["result"], "opened")
        self.assertNotIn("sub says hello", texts)

    def test_subagents_optional(self):
        out = self.idx.open_transcript(MIXED_SID, "test-mac", include_subagents=True)
        self.assertTrue(any(m["subagent"] and m["agent_id"] == "a1" for m in out["messages"]))

    def test_audit_written_before_return(self):
        idx = self.make_index(audit_log=FailingAudit())
        with self.assertRaises(AuditError):
            idx.open_transcript(MIXED_SID, "test-mac")
        idx.close()

    def test_real_audit_log_line(self):
        adir = os.path.join(self.tmp, "audit")
        idx = self.make_index(audit_log=AuditLog(adir))
        idx.open_transcript(MIXED_SID, "test-mac")
        idx.close()
        files = os.listdir(adir)
        self.assertEqual(len(files), 1)
        line = json.loads(slurp(os.path.join(adir, files[0])).strip())
        self.assertEqual(line["action"], "transcript_open")
        self.assertEqual(line["session"], MIXED_SID)
        self.assertNotIn("sk-ant", json.dumps(line))

    def test_not_found_logged_and_raises(self):
        with self.assertRaises(KeyError):
            self.idx.open_transcript("no-such-session", "test-mac")
        self.assertEqual(self.audit.records[-1]["result"], "not_found")

    def test_bad_session_id(self):
        for bad in ("../x", "", "a/b", None, "x" * 200):
            with self.assertRaises(sx.SearchError):
                self.idx.open_transcript(bad, "test-mac")
        self.assertEqual(self.audit.records, [])


class TestOpenTranscriptRetention(Base):
    OLD = "aaaaaaaa-0000-0000-0000-000000000001"
    SPAN = "aaaaaaaa-0000-0000-0000-000000000002"

    def setUp(self):
        super().setUp()
        p = self.write(self.OLD + ".jsonl",
                       msg("user", "old question", NOW - 120 * DAY)
                       + msg("assistant", "old answer", NOW - 100 * DAY))
        os.utime(p, (NOW - 100 * DAY, NOW - 100 * DAY))
        self.write(self.SPAN + ".jsonl",
                   msg("user", "ancient part", NOW - 95 * DAY)
                   + msg("assistant", "recent part", NOW - 2 * DAY))

    def test_older_session_not_available_and_audited(self):
        with self.assertRaises(sx.NotAvailable) as cm:
            self.idx.open_transcript(self.OLD, "test-mac")
        self.assertIsInstance(cm.exception, KeyError)     # callers mapping KeyError still refuse
        self.assertIn("not available", str(cm.exception))
        rec = self.audit.records[-1]
        self.assertEqual(rec["action"], "transcript_open")
        self.assertEqual(rec["session"], self.OLD)
        self.assertEqual(rec["result"], "not_available")
        self.assertEqual(len(self.audit.records), 1)

    def test_not_available_even_with_new_mtime(self):
        # A copied or touched file is judged by its messages' times, not its mtime.
        os.utime(os.path.join(self.proj, self.OLD + ".jsonl"), (NOW, NOW))
        with self.assertRaises(sx.NotAvailable):
            self.idx.open_transcript(self.OLD, "test-mac")

    def test_spanning_session_opens_without_older_messages(self):
        out = self.idx.open_transcript(self.SPAN, "test-mac")
        texts = [m["text"] for m in out["messages"]]
        self.assertEqual(texts, ["recent part"])
        self.assertEqual(out["older_messages_cut"], 1)
        self.assertEqual(self.audit.records[-1]["result"], "opened")

    def test_window_is_configurable(self):
        idx = self.make_index(retention_days=200)
        try:
            out = idx.open_transcript(self.OLD, "test-mac")
            self.assertEqual(len(out["messages"]), 2)
        finally:
            idx.close()
        idx = self.make_index(retention_days=1)
        try:
            with self.assertRaises(sx.NotAvailable):
                idx.open_transcript(self.SPAN, "test-mac")
        finally:
            idx.close()

    def test_empty_old_session_by_mtime(self):
        empty = "aaaaaaaa-0000-0000-0000-000000000003"
        p = self.write(empty + ".jsonl", json.dumps({"type": "system"}) + "\n")
        os.utime(p, (NOW - 91 * DAY, NOW - 91 * DAY))
        with self.assertRaises(sx.NotAvailable):
            self.idx.open_transcript(empty, "test-mac")
        os.utime(p, (NOW - DAY, NOW - DAY))
        self.assertEqual(self.idx.open_transcript(empty, "test-mac")["messages"], [])


if __name__ == "__main__":
    unittest.main()
