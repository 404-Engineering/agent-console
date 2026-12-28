"""FX4: follow-ups to FX1–FX3. Fake data only; HTTP tests bind 127.0.0.1 port 0.

- Transcript route paging: `before` / `after` / `limit` reach `open_transcript`; a rate-limited
  open answers 429 with a Retry-After header.
- Lifecycle argv is masked in the pending answer and /v1/pending; the hash stays on the raw argv.
- Search SCHEMA_VERSION 3: a format-2 index is rebuilt under FX3's index-time rules.
"""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import http.client
import json
import os
import unittest

from console_bridge import control
from console_bridge import search as sx
from console_bridge.server import retry_after_seconds
from tests import test_ap2_integration as ap2
from tests import test_routes_lifecycle as rl
from tests import test_search as ts
from tests.test_control_routes import RoutesCase

PATH = "/v1/transcripts/" + ap2.SID


class TranscriptRoutePaging(ap2.Base, unittest.TestCase):
    READ_ONLY = True

    def raw_get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), (json.loads(data) if data else None)
        finally:
            conn.close()

    def texts(self, body):
        return [m["text"] for m in body["messages"]]

    def test_pages_back_then_forward(self):
        status, newest = self.get(PATH + "?limit=2")
        self.assertEqual(status, 200, newest)
        self.assertEqual(newest["limit"], 2)
        self.assertEqual(self.texts(newest), ["zebra three", "[line hidden]"])
        for field in ("session_id", "department", "server", "hidden_lines", "older_messages_cut",
                      "partial", "subagent_files_skipped", "generated_at"):
            self.assertIn(field, newest)
        self.assertIsNotNone(newest["before_cursor"])

        status, older = self.get(PATH + "?limit=2&before=" + newest["before_cursor"])
        self.assertEqual(status, 200, older)
        self.assertEqual(self.texts(older), ["find the zebra", "another zebra here"])
        self.assertIsNone(older["before_cursor"])                 # reached the start

        status, fwd = self.get(PATH + "?limit=2&after=" + older["after_cursor"])
        self.assertEqual(status, 200, fwd)
        self.assertEqual(self.texts(fwd), ["zebra three", "[line hidden]"])

        status, empty = self.get(PATH + "?after=" + newest["after_cursor"])
        self.assertEqual((status, empty["messages"]), (200, []))   # nothing new yet

        proj = os.path.join(self.config.transcripts_root, "-home-user-agents-workshop")
        with open(os.path.join(proj, ap2.SID + ".jsonl"), "a") as f:
            f.write(ap2.transcript(["a later zebra"], ap2.NOW - 60))
        status, later = self.get(PATH + "?after=" + empty["after_cursor"])
        self.assertEqual((status, self.texts(later)), (200, ["a later zebra"]))
        pages = [l.get("page") for l in self.audit_lines() if l.get("action") == "transcript_open"]
        self.assertEqual(pages, ["first", "before", "after", "after", "after"])

    def test_default_limit_is_200(self):
        status, body = self.get(PATH)
        self.assertEqual((status, body["limit"]), (200, sx.TRANSCRIPT_DEFAULT_MESSAGES))
        self.assertEqual(self.get(PATH + "?limit=500")[1]["limit"], 500)

    def test_bad_limit_and_cursors_are_400(self):
        for q in ("limit=0", "limit=501", "limit=-1", "limit=abc", "limit=2.5"):
            with self.subTest(q=q):
                self.assertEqual(self.get(PATH + "?" + q),
                                 (400, {"error": "bad request", "field": "limit"}))
        good = self.get(PATH + "?limit=1")[1]
        self.assertEqual(self.get(PATH + "?before=%s&after=%s" % (good["before_cursor"],
                                                                  good["after_cursor"])),
                         (400, {"error": "bad request", "field": "before"}))
        self.assertEqual(self.get(PATH + "?before=c1.notbase64!!")[0], 400)
        self.assertEqual(self.get(PATH + "?before=nonsense")[1].get("field"), "before")
        self.assertEqual(self.get(PATH + "?after=c1.e30")[1].get("field"), "after")
        self.assertEqual(self.get(PATH + "?after=" + "c1." + "A" * 1900)[1].get("field"), "after")
        self.assertEqual(self.get(PATH + "?after=" + "c1." + "A" * 9000)[0], 414)   # server's URL cap

    def test_rate_limited_open_is_429_with_retry_after(self):
        for _ in range(sx.TRANSCRIPT_RATE_LIMIT):
            self.assertEqual(self.get(PATH + "?limit=1")[0], 200)
        status, headers, body = self.raw_get(PATH + "?limit=1")
        self.assertEqual(status, 429, body)
        self.assertEqual(body["error"], "rate_limited")
        self.assertGreater(body["retry_after"], 0)
        self.assertIn("Retry-After", headers)
        secs = int(headers["Retry-After"])
        self.assertGreaterEqual(secs, 1)
        self.assertGreaterEqual(secs, body["retry_after"])
        self.assertLessEqual(secs, 61)
        opened = [l for l in self.audit_lines() if l.get("action") == "transcript_open"]
        self.assertEqual(len(opened), sx.TRANSCRIPT_RATE_LIMIT)    # the refused one is not audited
        self.as_node(ap2.IPHONE)
        self.assertEqual(self.get(PATH + "?limit=1")[0], 200)     # another device has its own budget

    def test_search_429_also_carries_retry_after(self):
        for _ in range(5):                                         # Base: search_rate_limit=5
            self.get("/v1/search?q=zebra")
        status, headers, body = self.raw_get("/v1/search?q=zebra")
        self.assertEqual(status, 429, body)
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)


SECRET_ITEM = "GITLAB_TOKEN=abcdefgh12345678"        # fake; the same value test_ap2 uses
SPLIT_VALUE = "abcdefgh12345678"                    # secret only as `--token=<value>`
SECRET_DEPTS = {"departments": [
    {"id": "ops", "name": "Ops", "folder": "agents/ops", "server_id": "linux",
     "workspaces": ["ops"], "start": ["~/bin/ops-start", SECRET_ITEM, "--token", SPLIT_VALUE, "eng"]},
]}
MASKED_ARGV = [rl.HOME + "/bin/ops-start", "[hidden]", "--token", "[hidden]", "eng"]
RAW_ARGV = [rl.HOME + "/bin/ops-start", SECRET_ITEM, "--token", SPLIT_VALUE, "eng"]


class LifecycleArgvMasked(RoutesCase):
    def runtime_kwargs(self):
        self.runner = rl.Runner()
        return {"lifecycle_runner": self.runner, "lifecycle_home": rl.HOME,
                "lifecycle_push_async": False}

    def setUp(self):
        super().setUp()
        rl.write(self.config.departments_path, json.dumps(SECRET_DEPTS))
        os.makedirs(os.path.join(self.config.agents_root, "ops"), exist_ok=True)

    def test_argv_masked_in_pending_and_listing_and_confirm_still_works(self):
        status, body = self.post("/v1/departments/ops/start", {})
        self.assertEqual(status, 202, body)
        p = body["pending"]
        self.assertEqual(p["argv"], MASKED_ARGV)
        status, listing = self.request("GET", "/v1/pending")
        self.assertEqual(status, 200, listing)
        self.assertEqual([x["argv"] for x in listing["pending"]], [MASKED_ARGV])
        self.assertNotIn(SPLIT_VALUE, json.dumps(body) + json.dumps(listing))
        # the hash is of the raw argv: confirming with the hash we were given runs the raw argv
        status, done = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"], "typed_name": "Ops"})
        self.assertEqual(status, 200, done)
        self.assertEqual(self.runner.calls,
                         [(tuple(RAW_ARGV), os.path.join(self.config.agents_root, "ops"))])

    def test_mask_argv_unit(self):
        self.assertEqual(control.mask_argv(["a", "--password", "hunter2xyz", "--verbose", 3]),
                         ["a", "--password", "[hidden]", "--verbose", 3])
        self.assertEqual(control.mask_argv([]), [])
        raw = {"department": "ops", "argv": RAW_ARGV}
        self.assertEqual(control.lifecycle_fields(raw)["argv"], RAW_ARGV)   # audit form unchanged
        self.assertEqual(control.lifecycle_fields(raw, mask=True)["argv"], MASKED_ARGV)


class SchemaVersion3Rebuild(ts.Base):
    """A format-2 index (X1F rules) holding a key wrapped across two lines, which only FX3's
    joined-line rule catches, is emptied and rebuilt as format 3 without it."""
    KEY = "sk-" + "FAKEfake12345678FAKEfake"
    WRAPPED = "it is " + KEY[:12] + "\n" + KEY[12:]

    def test_format2_index_rebuilt(self):
        self.assertEqual(sx.SCHEMA_VERSION, 3)
        self.write("s1.jsonl", ts.msg("user", "keep keepword\n" + self.WRAPPED, ts.NOW - ts.DAY))
        self.assertEqual(self.idx.update()["secret_lines_dropped"], 2)
        conn = self.idx._db()                      # make it look as format 2 left it
        conn.execute("BEGIN")
        conn.execute("UPDATE messages SET text = text || ?", ("\n" + self.WRAPPED,))
        conn.execute("COMMIT")
        conn.execute("PRAGMA user_version=2")
        self.idx.close()
        self.assertIn(b"FAKEfake", ts.slurp(os.path.join(self.sdir, "index.db"), "rb"))

        self.idx = self.make_index()
        before = self.idx.rebuilds
        stats = self.idx.update()
        self.assertEqual(self.idx.rebuilds, before + 1)
        self.assertEqual(stats["files_read"], 1)                 # re-read from the transcript
        self.assertEqual(stats["secret_lines_dropped"], 2)
        self.assertIn("format 2", self.idx.last_problem)
        self.assertEqual(self.count("keepword"), 1)
        self.assertEqual(self.idx._db().execute("PRAGMA user_version").fetchone()[0], 3)
        self.idx.close()
        self.assertFalse(os.path.exists(os.path.join(self.sdir, "index.db.corrupt")))
        self.assertNotIn(b"FAKEfake", ts.slurp(os.path.join(self.sdir, "index.db"), "rb"))
        self.idx = self.make_index()                             # format 3 now: not rebuilt again
        self.assertEqual(self.idx.update()["files_read"], 0)


class RetryAfterSeconds(unittest.TestCase):
    def test_rounding_and_bounds(self):
        self.assertEqual(retry_after_seconds({"retry_after": 0.2}), 1)
        self.assertEqual(retry_after_seconds({"retry_after": 1.0}), 1)
        self.assertEqual(retry_after_seconds({"retry_after": 1.1}), 2)
        self.assertEqual(retry_after_seconds({"retry_after": 59.9}), 60)
        self.assertEqual(retry_after_seconds({"retry_after": 10 ** 9}), 3600)
        self.assertEqual(retry_after_seconds({"retry_after": float("inf")}), 3600)
        for bad in ({}, {"retry_after": None}, {"retry_after": "5"}, {"retry_after": True},
                    {"retry_after": float("nan")}, None, []):
            with self.subTest(bad=bad):
                self.assertIsNone(retry_after_seconds(bad))


if __name__ == "__main__":
    unittest.main()
