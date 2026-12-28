"""FX3 / SR1 F5: opening a transcript is bounded (bytes and messages per request), paged by
cursor, and rate-limited per device. Fake data only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import builtins
import json
import os
import unittest
from unittest import mock

from console_bridge import search as sx
from tests import test_ap2_integration as ap2
from tests.test_search import DAY, NOW, Base, msg

SID = "bbbbbbbb-0000-0000-0000-000000000001"


class CountingOpen:
    """Stands in for `open` inside search.py: counts bytes read from transcript files."""

    def __init__(self):
        self.read = 0

    def __call__(self, path, mode="r", *a, **kw):
        fh = builtins.open(path, mode, *a, **kw)
        if "b" not in mode or not str(path).endswith(".jsonl"):
            return fh
        outer = self
        orig = fh.read

        def read(n=-1):
            data = orig(n)
            outer.read += len(data)
            return data
        fh.read = read
        return fh


class PagingBase(Base):
    def page_all(self, sid=SID, direction="before", limit=50, subagents=False, start=None):
        """Every page in one direction; returns (texts in reading order, pages)."""
        pages, texts = [], []
        cur = start
        for _ in range(500):
            kw = {"limit": limit}
            if cur is not None:
                kw[direction] = cur
            self.idx.transcript_limiter.limit = 10 ** 9
            out = self.idx.open_transcript(sid, "phone", include_subagents=subagents, **kw)
            pages.append(out)
            chunk = [m["text"] for m in out["messages"]]
            texts.extend(reversed(chunk) if direction == "before" else chunk)
            nxt = out["before_cursor" if direction == "before" else "after_cursor"]
            if direction == "before" and nxt is None:
                break
            if direction == "after" and not out["messages"] and not out["partial"]:
                break
            cur = nxt
        return texts, pages


class BoundedPages(PagingBase):
    def setUp(self):
        super().setUp()
        rows = "".join(msg("user" if i % 2 else "assistant", "m%04d" % i, NOW - DAY + i)
                       for i in range(1200))
        self.write(SID + ".jsonl", rows)

    def test_default_is_newest_page_with_cursors(self):
        out = self.idx.open_transcript(SID, "phone")
        self.assertEqual(len(out["messages"]), sx.TRANSCRIPT_DEFAULT_MESSAGES)
        self.assertEqual(out["messages"][-1]["text"], "m1199")
        self.assertEqual(out["messages"][0]["text"], "m%04d" % (1200 - sx.TRANSCRIPT_DEFAULT_MESSAGES))
        self.assertTrue(out["before_cursor"].startswith("c1."))
        self.assertTrue(out["after_cursor"].startswith("c1."))
        self.assertEqual(out["limit"], sx.TRANSCRIPT_DEFAULT_MESSAGES)

    def test_paging_back_returns_every_message_once_in_order(self):
        texts, pages = self.page_all(limit=70)
        self.assertEqual(texts, ["m%04d" % i for i in reversed(range(1200))])
        self.assertIsNone(pages[-1]["before_cursor"])
        self.assertTrue(all(len(p["messages"]) <= 70 for p in pages))

    def test_after_cursor_returns_only_new_messages(self):
        out = self.idx.open_transcript(SID, "phone", limit=10)
        cur = out["after_cursor"]
        self.assertEqual(self.idx.open_transcript(SID, "phone", after=cur)["messages"], [])
        path = os.path.join(self.proj, SID + ".jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(msg("user", "new one", NOW))
            fh.write(msg("user", "half written", NOW + 1)[:30])     # unfinished last line
        out = self.idx.open_transcript(SID, "phone", after=cur)
        self.assertEqual([m["text"] for m in out["messages"]], ["new one"])
        cur = out["after_cursor"]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(msg("user", "half written", NOW + 1)[30:])
        out = self.idx.open_transcript(SID, "phone", after=cur)
        self.assertEqual([m["text"] for m in out["messages"]], ["half written"])

    def test_after_from_the_oldest_page_walks_forward(self):
        _, pages = self.page_all(limit=400)
        first = pages[-1]                      # the oldest page
        texts, _ = self.page_all(direction="after", limit=300, start=first["after_cursor"])
        self.assertEqual(texts, ["m%04d" % i for i in range(400, 1200)])

    def test_bytes_read_per_request_are_capped(self):
        counter = CountingOpen()
        with mock.patch.object(sx, "TRANSCRIPT_MAX_BYTES", 32 * 1024), \
                mock.patch.object(sx, "TRANSCRIPT_MIN_FILE_BYTES", 16 * 1024), \
                mock.patch.object(sx, "_READ_CHUNK", 4096), \
                mock.patch.object(sx, "open", counter, create=True):
            out = self.idx.open_transcript(SID, "phone", limit=500)
            self.assertTrue(out["partial"])
            self.assertLess(counter.read, 32 * 1024 + 2 * 4096)
            self.assertGreater(len(out["messages"]), 0)
            self.assertLess(len(out["messages"]), 500)
            # Paging still reaches the start, every message once.
            texts, pages = self.page_all(limit=500)
        self.assertEqual(texts, ["m%04d" % i for i in reversed(range(1200))])

    def test_limit_and_cursor_validation(self):
        for bad in (0, 501, -1, True, "5"):
            with self.assertRaises(sx.CursorError):
                self.idx.open_transcript(SID, "phone", limit=bad)
        out = self.idx.open_transcript(SID, "phone", limit=5)
        for bad in ("", "c1.", "c1.!!!", "x" + out["before_cursor"], "c1." + "A" * 9000,
                    sx._encode_cursor({"m": -1}), sx._encode_cursor({"q": 1, "m": 0}),
                    sx._encode_cursor({"m": "1"}), sx._encode_cursor({"s:../x": 1, "m": 0}),
                    sx._encode_cursor({"s:a": 1})):
            with self.assertRaises(sx.CursorError, msg=bad[:40]):
                self.idx.open_transcript(SID, "phone", before=bad)
        with self.assertRaises(sx.CursorError):
            self.idx.open_transcript(SID, "phone", before=out["before_cursor"],
                                     after=out["after_cursor"])
        self.assertTrue(issubclass(sx.CursorError, sx.SearchError))

    def test_audit_line_names_the_page(self):
        out = self.idx.open_transcript(SID, "phone", limit=5)
        self.idx.open_transcript(SID, "phone", before=out["before_cursor"], limit=5)
        self.idx.open_transcript(SID, "phone", after=out["after_cursor"], limit=5)
        self.assertEqual([r["page"] for r in self.audit.records], ["first", "before", "after"])
        self.assertTrue(all(r["action"] == "transcript_open" for r in self.audit.records))


class LongLinesAndSubagents(PagingBase):
    def test_line_longer_than_the_cap_is_skipped_never_held(self):
        big = msg("user", "B" * 5000, NOW - DAY + 5)
        rows = "".join(msg("user", "a%d" % i, NOW - DAY + i) for i in range(5)) + big + \
            "".join(msg("user", "c%d" % i, NOW - DAY + 10 + i) for i in range(5))
        self.write(SID + ".jsonl", rows)
        with mock.patch.object(sx, "TRANSCRIPT_MAX_LINE_BYTES", 1024), \
                mock.patch.object(sx, "_READ_CHUNK", 256):
            back, _ = self.page_all(limit=3)
            first = self.idx.open_transcript(SID, "phone", limit=500)
            oldest, = [p for p in self.page_all(limit=500)[1] if p["before_cursor"] is None]
            fwd, _ = self.page_all(direction="after", limit=3,
                                   start=sx._encode_cursor({"m": 0}))
        want = ["c%d" % i for i in reversed(range(5))] + ["a%d" % i for i in reversed(range(5))]
        self.assertEqual(back, want)
        self.assertEqual(fwd, list(reversed(want)))
        self.assertEqual(len(first["messages"]), 10)
        self.assertEqual(len(oldest["messages"]), 10)

    def test_skip_limit_stops_inside_a_huge_line_and_paging_continues(self):
        rows = msg("user", "before", NOW - DAY) + msg("user", "H" * 20000, NOW - DAY + 1) + \
            msg("user", "after", NOW - DAY + 2)
        self.write(SID + ".jsonl", rows)
        with mock.patch.object(sx, "TRANSCRIPT_MAX_LINE_BYTES", 1024), \
                mock.patch.object(sx, "TRANSCRIPT_SKIP_BYTES", 2048), \
                mock.patch.object(sx, "TRANSCRIPT_MAX_BYTES", 1024), \
                mock.patch.object(sx, "TRANSCRIPT_MIN_FILE_BYTES", 1024), \
                mock.patch.object(sx, "_READ_CHUNK", 512):
            back, pages = self.page_all(limit=10)
            fwd, _ = self.page_all(direction="after", limit=10,
                                   start=sx._encode_cursor({"m": 0}))
        self.assertEqual(back, ["after", "before"])
        self.assertGreater(len(pages), 3)          # it took several bounded requests
        self.assertEqual(fwd, ["before", "after"])

    def test_subagent_pages_are_merged_in_time_order(self):
        main = "".join(msg("user", "main%03d" % i, NOW - DAY + 2 * i) for i in range(60))
        sub = "".join(msg("assistant", "sub%03d" % i, NOW - DAY + 2 * i + 1, isSidechain=True)
                      for i in range(60))
        self.write(SID + ".jsonl", main)
        self.write(os.path.join(SID, "subagents", "agent-a1.jsonl"), sub)
        texts, _ = self.page_all(limit=7, subagents=True)
        want = []
        for i in range(60):
            want += ["main%03d" % i, "sub%03d" % i]
        self.assertEqual(texts, list(reversed(want)))
        out = self.idx.open_transcript(SID, "phone", include_subagents=True, limit=4)
        self.assertEqual([m["agent_id"] for m in out["messages"]], [None, "a1", None, "a1"])

    def test_subagent_files_are_capped(self):
        self.write(SID + ".jsonl", msg("user", "main", NOW - DAY))
        for i in range(sx.TRANSCRIPT_MAX_SUBAGENT_FILES + 3):
            self.write(os.path.join(SID, "subagents", "agent-s%02d.jsonl" % i),
                       msg("assistant", "s%02d" % i, NOW - DAY + i, isSidechain=True))
        out = self.idx.open_transcript(SID, "phone", include_subagents=True)
        self.assertEqual(out["subagent_files_skipped"], 3)
        self.assertEqual(len(out["messages"]), sx.TRANSCRIPT_MAX_SUBAGENT_FILES + 1)


class Retention(PagingBase):
    def test_paging_back_stops_at_the_window(self):
        rows = "".join(msg("user", "old%d" % i, NOW - 100 * DAY + i) for i in range(5)) + \
            "".join(msg("user", "new%d" % i, NOW - DAY + i) for i in range(5))
        self.write(SID + ".jsonl", rows)
        texts, pages = self.page_all(limit=2)
        self.assertEqual(texts, ["new%d" % i for i in reversed(range(5))])
        self.assertEqual(pages[-1]["older_messages_cut"], 1)
        self.assertIsNone(pages[-1]["before_cursor"])


class RateLimit(Base):
    def setUp(self):
        super().setUp()
        self.write(SID + ".jsonl", msg("user", "hello", NOW - DAY))

    def test_ten_a_minute_per_device(self):
        for _ in range(sx.TRANSCRIPT_RATE_LIMIT):
            self.idx.open_transcript(SID, "phone")
        n = len(self.audit.records)
        with self.assertRaises(sx.TranscriptRateLimited) as cm:
            self.idx.open_transcript(SID, "phone")
        e = cm.exception
        self.assertIsInstance(e, sx.RateLimited)       # a route catching RateLimited: 429
        self.assertIsInstance(e, OSError)              # today's route: 503, never 500
        self.assertGreater(e.retry_after, 0)
        self.assertIn("transcript rate limit", str(e))
        self.assertEqual(len(self.audit.records), n)   # refused before any reading or audit
        self.idx.open_transcript(SID, "ipad")          # another device is not affected
        self.clock.t += 61
        self.idx.open_transcript(SID, "phone")
        days = self.idx.counter.read()
        self.assertEqual(days["2026-12-18"]["phone"]["transcript_rate_limited"], 1)

    def test_search_and_transcript_limits_are_separate(self):
        for _ in range(sx.TRANSCRIPT_RATE_LIMIT):
            self.idx.open_transcript(SID, "phone")
        self.idx.search("hello", device="phone")


class RouteToday(ap2.Base, unittest.TestCase):
    """The route as FX1 left it (no cursor parameters yet): bounded, and the limit is never a 500."""
    READ_ONLY = True

    def test_route_returns_a_bounded_page_and_refuses_the_eleventh(self):
        path = "/v1/transcripts/" + ap2.SID
        for _ in range(sx.TRANSCRIPT_RATE_LIMIT):
            status, body = self.get(path)
            self.assertEqual(status, 200, body)
            self.assertIn("before_cursor", body)
            self.assertIn("after_cursor", body)
            self.assertEqual(body["limit"], sx.TRANSCRIPT_DEFAULT_MESSAGES)
        status, body = self.get(path)
        self.assertIn(status, (429, 503), body)        # 429 once the route maps RateLimited
        self.as_node(ap2.IPHONE)
        self.assertEqual(self.get(path)[0], 200)       # another device has its own budget


if __name__ == "__main__":
    unittest.main()
