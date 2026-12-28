import tests  # noqa: F401  (FX0 tripwire; must be first)
import json
import os
import shutil
import tempfile
import threading
import unittest

from console_bridge import routes_waiting
from console_bridge.readers import waiting as reader
from tests import test_ap2_integration as ap2


def item_text(options="[A, B]", recommended=None, item_id="x-001"):
    lines = ["---", "id: %s" % item_id, "status: open", "kind: decision", "from: workshop",
             "created: 2026-12-18T09:00"]
    if options is not None:
        lines.append("options: %s" % options)
    if recommended is not None:
        lines.append("recommended: %s" % recommended)
    return "\n".join(lines + ["---", "Pick one.", ""])


class RecommendedTests(unittest.TestCase):
    def test_valid_recommended(self):
        it = reader.parse_item(item_text(recommended="A"))
        self.assertEqual((it.recommended, it.problems), ("A", ()))

    def test_absent_is_none_without_problem(self):
        it = reader.parse_item(item_text())
        self.assertEqual((it.recommended, it.problems), (None, ()))

    def test_not_an_option_loads_with_none_and_problem(self):
        it = reader.parse_item(item_text(recommended="C"))
        self.assertEqual(it.recommended, None)
        self.assertEqual(it.problems, ("recommended is not one of the options",))

    def test_no_options_is_a_problem(self):
        it = reader.parse_item(item_text(options=None, recommended="A"))
        self.assertEqual((it.recommended, len(it.problems)), (None, 1))

    def test_list_value_is_malformed(self):
        with self.assertRaises(reader.WaitingParseError):
            reader.parse_item(item_text(recommended="[A, B]"))

    def test_not_kept_in_extra(self):
        self.assertNotIn("recommended", reader.parse_item(item_text(recommended="A")).extra)

    def test_read_waiting_reports_problem_and_keeps_item(self):
        d = tempfile.mkdtemp(prefix="w3-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        with open(os.path.join(d, "a.md"), "w") as f:
            f.write(item_text(recommended="C"))
        items, problems = reader.read_waiting(d)
        self.assertEqual([i.id for i in items], ["x-001"])
        self.assertEqual(problems, [("a.md", "recommended is not one of the options")])


class SeenStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="w3-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "state", "waiting-seen.json")
        self.store = routes_waiting.SeenStore(self.path)

    def test_first_mark_wins(self):
        self.assertEqual(self.store.mark("a", "Mac", 100.0), (False, 100.0, "Mac"))
        self.assertEqual(self.store.mark("a", "iPhone", 200.0), (True, 100.0, "Mac"))
        self.assertEqual(self.store.get("a"), (100.0, "Mac"))
        self.assertEqual(self.store.get("b"), (None, None))

    def test_atomic_file_and_no_tmp_left(self):
        self.store.mark("a", "Mac", 1.0)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["waiting-seen.json"])
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"items": {"a": {"seen_at": 1.0, "seen_by": "Mac"}}})

    def test_prunes_old_entries_of_gone_items_only(self):
        day = 86400.0
        self.store.mark("gone", "Mac", 0.0)
        self.store.mark("live", "Mac", 0.0, live_ids=["live", "gone"])
        self.store.mark("new", "Mac", 31 * day, live_ids=["live"])
        self.assertEqual(self.store.get("gone"), (None, None))
        self.assertEqual(self.store.get("live")[0], 0.0)
        self.assertEqual(self.store.get("new")[0], 31 * day)

    def test_corrupt_file_reads_as_empty(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{nope")
        self.assertEqual(self.store.get("a"), (None, None))
        self.assertEqual(self.store.mark("a", "Mac", 5.0)[0], False)

    def test_concurrent_marks_one_winner(self):
        out = []
        ts = [threading.Thread(target=lambda n=n: out.append(self.store.mark("a", "d%d" % n, 1.0)))
              for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sum(1 for already, _, _ in out if not already), 1)

    def test_extra_fields(self):
        it = reader.parse_item(item_text(recommended="B"))
        self.assertEqual(routes_waiting.waiting_extra_fields(it),
                         {"recommended": "B", "seen_at": None, "seen_by": None})
        self.store.mark("x-001", "Mac", 7.0)
        self.assertEqual(routes_waiting.waiting_extra_fields(it, self.store),
                         {"recommended": "B", "seen_at": 7.0, "seen_by": "Mac"})


class SeenRouteTests(ap2.Base, unittest.TestCase):
    READ_ONLY = False
    ID = ap2.WAITING_ID

    def seen_lines(self):
        return [l for l in self.audit_lines() if l.get("event") == "waiting.seen"]

    def test_first_call_then_idempotent(self):
        status, body = self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"seen", "already", "seen_at", "seen_by"})
        self.assertEqual((body["seen"], body["already"]), (True, False))
        self.assertEqual(body["seen_by"], "Mac")
        self.assertEqual(len(self.seen_lines()), 1)
        self.assertEqual(self.seen_lines()[0]["item"], self.ID)
        self.assertEqual(self.seen_lines()[0]["device"], "Mac")
        status, again = self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        self.assertEqual((status, again["already"]), (200, True))
        self.assertEqual((again["seen_at"], again["seen_by"]), (body["seen_at"], body["seen_by"]))
        self.assertEqual(len(self.seen_lines()), 1)

    def test_first_device_stays_when_another_calls(self):
        self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        self.as_node(ap2.IPHONE)
        status, body = self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        self.assertEqual((status, body["already"], body["seen_by"]), (200, True, "Mac"))

    def test_unknown_id_404(self):
        for bad in ("nope-001", "..x", "a%2Fb"):
            with self.subTest(item=bad):
                status, body = self.request("POST", "/v1/waiting/%s/seen" % bad)
                self.assertEqual((status, body["code"]), (404, "not_found"))
        self.assertEqual(self.seen_lines(), [])

    def test_origin_refused(self):
        status, _ = self.request("POST", "/v1/waiting/%s/seen" % self.ID,
                                 headers={"Origin": "https://example.com"})
        self.assertEqual(status, 403)
        self.assertFalse(os.path.exists(os.path.join(self.config.state_dir, "waiting-seen.json")))

    def test_waiting_file_untouched_and_state_file_written(self):
        p = os.path.join(self.config.agents_root, "waiting", "w1.md")
        with open(p, "rb") as f:
            before = f.read()
        self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), before)
        with open(os.path.join(self.config.state_dir, "waiting-seen.json")) as f:
            self.assertIn(self.ID, json.load(f)["items"])

    def test_audit_failure_writes_nothing(self):
        def boom(rec):
            raise OSError("disk")
        orig = self.rt.app.audit.append
        self.rt.app.audit.append = boom
        try:
            status, body = self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        finally:
            self.rt.app.audit.append = orig
        self.assertEqual((status, body), (503, {"error": "unavailable"}))
        self.assertFalse(os.path.exists(os.path.join(self.config.state_dir, "waiting-seen.json")))

    def test_store_feeds_the_get_fields(self):
        self.request("POST", "/v1/waiting/%s/seen" % self.ID)
        items, _ = self.rt.waiting_items()
        f = routes_waiting.waiting_extra_fields(items[0], routes_waiting.seen_store_for(self.rt))
        self.assertEqual(f["seen_by"], "Mac")
        self.assertIsNone(f["recommended"])


class SeenRouteReadOnlyTest(ap2.Base, unittest.TestCase):
    READ_ONLY = True

    def test_404_when_read_only(self):
        for headers in (None,):
            status, body = self.request("POST", "/v1/waiting/%s/seen" % ap2.WAITING_ID, headers=headers)
            self.assertEqual((status, body), (404, {"error": "not found"}))
        self.assertFalse(os.path.exists(os.path.join(self.config.state_dir, "waiting-seen.json")))


def write_item(test, recommended):
    """Rewrite the base test's waiting item (options A, B) with a recommended line, then reload."""
    path = os.path.join(test.config.agents_root, "waiting", "w1.md")
    with open(path, "w") as f:
        f.write(item_text(recommended=recommended, item_id=ap2.WAITING_ID))
    test.rt.invalidate("waiting")


class GetWaitingFieldsReadOnlyTest(ap2.Base, unittest.TestCase):
    READ_ONLY = True

    def test_recommended_shown_and_seen_null(self):
        write_item(self, "A")
        status, body = self.get("/v1/waiting")
        self.assertEqual(status, 200, body)
        item = body["items"][0]
        self.assertEqual((item["id"], item["recommended"]), (ap2.WAITING_ID, "A"))
        self.assertIsNone(item["seen_at"])
        self.assertIsNone(item["seen_by"])

    def test_seen_shown_from_existing_record_when_read_only(self):
        # Read-only mode cannot mark items seen, but it still shows a record another mode wrote.
        write_item(self, "A")
        os.makedirs(self.config.state_dir, exist_ok=True)
        with open(os.path.join(self.config.state_dir, "waiting-seen.json"), "w") as f:
            json.dump({"items": {ap2.WAITING_ID: {"seen_at": 1797590000.0, "seen_by": "iPhone"}}}, f)
        status, body = self.get("/v1/waiting")
        item = body["items"][0]
        self.assertEqual((item["seen_at"], item["seen_by"]), (1797590000.0, "iPhone"))
        self.assertEqual(item["recommended"], "A")


class GetWaitingFieldsReadWriteTest(ap2.Base, unittest.TestCase):
    READ_ONLY = False

    def test_seen_shown_after_post(self):
        write_item(self, "B")
        status, _ = self.request("POST", "/v1/waiting/%s/seen" % ap2.WAITING_ID)
        self.assertEqual(status, 200)
        status, body = self.get("/v1/waiting")
        item = body["items"][0]
        self.assertEqual(item["recommended"], "B")
        self.assertIsInstance(item["seen_at"], float)
        self.assertEqual(item["seen_by"], "Mac")

    def test_unseen_before_post(self):
        write_item(self, "B")
        item = self.get("/v1/waiting")[1]["items"][0]
        self.assertEqual((item["seen_at"], item["seen_by"]), (None, None))


class GetWaitingBadRecommendedTest(ap2.Base, unittest.TestCase):
    READ_ONLY = True

    def test_bad_recommended_shows_null_and_problem(self):
        write_item(self, "C")
        status, body = self.get("/v1/waiting")
        self.assertEqual(status, 200, body)
        item = body["items"][0]
        self.assertEqual((item["id"], item["recommended"]), (ap2.WAITING_ID, None))
        self.assertIn({"file": "w1.md", "reason": "recommended is not one of the options"},
                      body["problems"])


if __name__ == "__main__":
    unittest.main()
