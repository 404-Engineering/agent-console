import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import datetime as dt
import json
import os
import re
import shutil
import stat
import tempfile
import unittest

from console_bridge import journal

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "journal")
NY = "America/New_York"
SECRET_BITS = ("sk-ant", "tskey", "glpat", "PRIVATE KEY", "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
               "FAKEFAKE", "yes please go ahead", "secret=abc", "/v1/")


def words(text):
    return len(re.findall(r"\S+", text))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="journal-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def copy_fixture(self, name):
        dst = os.path.join(self.tmp, name)
        shutil.copytree(os.path.join(FIX, name), dst)
        mt = os.path.join(dst, "mtimes.json")
        if os.path.exists(mt):
            with open(mt) as f:
                for rel, iso in json.load(f).items():
                    ts = dt.datetime.fromisoformat(iso).timestamp()
                    os.utime(os.path.join(dst, rel), (ts, ts))
        return dst

    def sources(self, root):
        j = lambda *p: os.path.join(root, *p)
        return dict(agents_root=j("agents"), audit_dir=j("audit"), jobs_dir=j("jobs"),
                    alerts_path=j("alerts.json"), waiting_dir=j("waiting"))

    def jdir(self):
        return os.path.join(self.tmp, "out", "journal")


class EmptyDay(Base):
    def test_empty_sources(self):
        empty = os.path.join(self.tmp, "nothing")
        os.makedirs(empty)
        text = journal.render_day("2026-12-10", agents_root=empty, audit_dir=empty + "/a",
                                  jobs_dir=empty + "/j", alerts_path=empty + "/x.json",
                                  waiting_dir=empty + "/w", now=dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc))
        self.assertIn("# Journal, 2026-12-10 (Thursday)", text)
        self.assertIn("Nothing recorded.", text)
        self.assertIn("No job runs recorded.", text)
        self.assertLess(words(text), 60)
        self.assertNotIn("so far", text)

    def test_none_sources(self):
        text = journal.render_day("2026-12-10", now=dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc))
        self.assertIn("Nothing.", text)

    def test_corrupt_sources_tolerated(self):
        root = os.path.join(self.tmp, "bad")
        os.makedirs(root + "/audit")
        os.makedirs(root + "/waiting")
        with open(root + "/audit/2026-12.jsonl", "w") as f:
            f.write("not json\n[1,2]\n\n{\"ts\": 5}\n")
        with open(root + "/alerts.json", "w") as f:
            f.write("{broken")
        with open(root + "/waiting/x.md", "w") as f:
            f.write("no front matter")
        text = journal.render_day("2026-12-10", audit_dir=root + "/audit", alerts_path=root + "/alerts.json",
                                  waiting_dir=root + "/waiting")
        self.assertIn("Nothing.", text)


class BusyDay(Base):
    def render(self):
        root = self.copy_fixture("busy")
        return journal.render_day("2026-12-17", tz=NY, now=dt.datetime(2026, 12, 18, 7, tzinfo=dt.timezone.utc),
                                  **self.sources(root))

    def test_content(self):
        t = self.render()
        self.assertIn("- **workshop**: 3 engineers started (opus-5-5 1, sonnet-5-5 2), 1 failed; "
                      "3 briefs written; 5 reports in: A1 report: skeleton, A2 report: client, A3 report and 2 more.", t)
        self.assertIn("- **ops**: 1 brief written.", t)
        self.assertIn("1 waiting item answered: Use Sonnet or Opus for X1?.", t)
        self.assertIn("1 prompt approved through the app.", t)
        self.assertIn("1 ran fine, 1 failed, 1 missed.", t)
        self.assertIn("Check: com.example.backup, com.example.close.", t)
        self.assertIn("2 opened (missed job com.example.backup, usage floor five_hour), 1 resolved.", t)
        self.assertIn("reads: iPhone 2, iPad 1", t)
        self.assertIn("actions: 1 refused, 2 sent; 1 request refused.", t)
        self.assertIn("2 items: An older open question, Approve the Syncthing ports?.", t)
        self.assertNotIn("Created the next day", t)
        self.assertNotIn("old brief", t)

    def test_no_forbidden_content(self):
        t = self.render()
        for bit in SECRET_BITS:
            self.assertNotIn(bit, t)

    def test_word_limit(self):
        self.assertLess(words(self.render()), journal.MAX_WORDS)

    def test_tiny_limit_collapses(self):
        root = self.copy_fixture("busy")
        t = journal.render_day("2026-12-17", tz=NY, now=dt.datetime(2026, 12, 18, 7, tzinfo=dt.timezone.utc),
                               max_words=85, **self.sources(root))
        self.assertNotIn("A1 report: skeleton", t)      # top-N dropped to 0 to fit
        self.assertIn("5 reports in", t)

    def test_derived_missed_and_late_jobs(self):
        from console_bridge.readers import jobs as J
        root = self.copy_fixture("busy")
        sched = J.Schedule.__new__(J.Schedule)

        class FakeSched:
            def fires_between(self, a, b):
                z = dt.timezone(dt.timedelta(hours=-5))
                return [dt.datetime(2026, 12, 17, 12, 0, tzinfo=z), dt.datetime(2026, 12, 17, 13, 0, tzinfo=z)]
        job = J.Job(label="com.example.noon", kind="systemd", schedule=FakeSched(), next_expected_at=None)
        t = journal.render_day("2026-12-17", tz=NY, now=dt.datetime(2026, 12, 18, 7, tzinfo=dt.timezone.utc),
                               job_defs=[job], **self.sources(root))
        self.assertIn("com.example.noon", t)
        self.assertIn("missed", t)


class SecretDay(Base):
    def test_secret_titles_and_audit_text_never_appear(self):
        root = self.copy_fixture("secret")
        t = journal.render_day("2026-12-16", tz=NY, now=dt.datetime(2026, 12, 17, 12, tzinfo=dt.timezone.utc),
                               **self.sources(root))
        for bit in SECRET_BITS:
            self.assertNotIn(bit, t)
        self.assertIn("5 reports in: demo-s1-report, Report: normal one", t)   # a secret title falls back to the file name
        self.assertIn("A clean question", t)
        self.assertNotIn("Rotate", t)

    def test_line_filter(self):
        md = "ok line\nhas sk-ant-xyz here\n-----BEGIN RSA PRIVATE KEY-----\nTSKEY-abc\nglpat-1\n" \
             + "a" * 40 + "\nfine again"
        self.assertEqual(journal.filter_secret_lines(md), "ok line\nfine again")

    def test_normal_names_not_flagged(self):
        self.assertFalse(journal.looks_secret("agent-console-j1-journal-2026-12-18 report"))
        self.assertFalse(journal.looks_secret("com.example.sensitive-morning"))


class DstDay(Base):
    def test_fall_back_day_is_25_hours(self):
        s, e = journal.day_window("2026-11-01", NY)
        self.assertEqual((e - s).total_seconds(), 25 * 3600)
        root = self.copy_fixture("dst")
        t = journal.render_day("2026-11-01", tz=NY, now=dt.datetime(2026, 11, 3, tzinfo=dt.timezone.utc),
                               **self.sources(root))
        self.assertIn("reads: iPhone 4", t)

    def test_spring_forward_day_is_23_hours(self):
        s, e = journal.day_window("2026-03-08", NY)
        self.assertEqual((e - s).total_seconds(), 23 * 3600)
        root = self.copy_fixture("dst-spring")
        t = journal.render_day("2026-03-08", tz=NY, now=dt.datetime(2026, 3, 10, tzinfo=dt.timezone.utc),
                               **self.sources(root))
        self.assertIn("reads: iPhone 2", t)

    def test_today_is_marked_so_far(self):
        t = journal.render_day("2026-11-01", tz=NY, now=dt.datetime(2026, 11, 1, 20, tzinfo=dt.timezone.utc))
        self.assertIn(", so far", t)


class Storage(Base):
    def test_build_writes_0600_atomic(self):
        root = self.copy_fixture("busy")
        now = dt.datetime(2026, 12, 18, 7, tzinfo=dt.timezone.utc)
        text = journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY, now=now, **self.sources(root))
        path = os.path.join(self.jdir(), "2026-12-17.md")
        with open(path) as f:
            self.assertEqual(f.read(), text)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.jdir()).st_mode), 0o700)
        self.assertEqual([n for n in os.listdir(self.jdir())], ["2026-12-17.md"])   # no temp left

    def test_today_rebuilds_past_day_is_cached(self):
        root = self.copy_fixture("busy")
        src = self.sources(root)
        now = dt.datetime(2026, 12, 17, 22, tzinfo=dt.timezone.utc)      # 17:00 on the 17th, NY
        a = journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY, now=now, **src)
        os.remove(os.path.join(root, "waiting", "b.md"))
        b = journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY, now=now, **src)
        self.assertNotEqual(a, b)                                          # today: rebuilt
        later = dt.datetime(2026, 12, 19, 12, tzinfo=dt.timezone.utc)
        os.remove(os.path.join(root, "waiting", "c.md"))
        c = journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY, now=later, **src)
        self.assertEqual(b, c)                                             # past: stored page
        d = journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY, now=later, force=True, **src)
        self.assertNotEqual(c, d)

    def test_build_today(self):
        now = dt.datetime(2026, 12, 18, 4, 55, tzinfo=dt.timezone.utc)    # 23:55 on the 17th, NY
        journal.build_today(journal_dir=self.jdir(), tz=NY, now=now)
        self.assertEqual(journal.list_days(self.jdir()), ["2026-12-17"])

    def test_list_and_read(self):
        self.assertEqual(journal.list_days(self.jdir()), [])
        self.assertIsNone(journal.read_day("2026-12-01", self.jdir()))
        os.makedirs(self.jdir())
        for n in ("2026-12-01.md", "2026-12-03.md", "notes.md", "2026-12-02.txt", ".journal-x.tmp"):
            with open(os.path.join(self.jdir(), n), "w") as f:
                f.write("x")
        self.assertEqual(journal.list_days(self.jdir()), ["2026-12-03", "2026-12-01"])
        self.assertEqual(journal.read_day("2026-12-03", self.jdir()), "x")

    def test_read_day_rejects_path_tricks(self):
        for bad in ("../../etc/passwd", "2026-12-1", "2026-12-01/../x", ""):
            with self.assertRaises(ValueError):
                journal.read_day(bad, self.jdir())

    def test_failed_write_leaves_no_temp(self):
        os.makedirs(self.jdir())
        os.makedirs(os.path.join(self.jdir(), "2026-12-17.md"))            # a directory in the way
        with self.assertRaises(OSError):
            journal.build_day("2026-12-17", journal_dir=self.jdir(), tz=NY,
                              now=dt.datetime(2026, 12, 17, 22, tzinfo=dt.timezone.utc))
        self.assertEqual(os.listdir(self.jdir()), ["2026-12-17.md"])


class Alerts(Base):
    def test_reads_w1_state_file(self):
        from console_bridge.alerts import AlertStore
        p = os.path.join(self.tmp, "a.json")
        st = AlertStore(p)
        st.open("linux", "stalled", "s1", "normal", 1765965600.0, "x")
        st.resolve(("linux", "stalled", "s1"), 1765969200.0)
        got = journal.read_alerts(p)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["kind"], got[0]["subject"]), ("stalled", "s1"))
        self.assertIsNotNone(got[0]["opened_at"])
        self.assertIsNotNone(got[0]["resolved_at"])

    def test_missing_corrupt_and_none(self):
        self.assertEqual(journal.read_alerts(os.path.join(self.tmp, "missing.json")), [])
        self.assertEqual(journal.read_alerts(None), [])
        p = os.path.join(self.tmp, "bad.json")
        with open(p, "w") as f:
            f.write("{broken")
        self.assertEqual(journal.read_alerts(p), [])
        self.assertTrue(os.path.exists(p))        # read-only: not moved to .bad


if __name__ == "__main__":
    unittest.main()
