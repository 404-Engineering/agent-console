"""routes_waiting.py over HTTP: the real app on 127.0.0.1 port 0, fake whois, fake herdr only."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import unittest

from console_bridge.readers import waiting as waiting_reader

from tests.test_control_routes import IPHONE, RoutesCase
from tests.test_server import PEER
from tests.test_waiting_answer import ITEM, ITEM_ID, item_text

PATH = "/v1/waiting/%s/answer" % ITEM_ID


class WaitingRoutesTest(RoutesCase):
    def setUp(self):
        super().setUp()
        self.folder = self.rt.waiting_dir
        os.makedirs(self.folder, exist_ok=True)
        self.path = os.path.join(self.folder, "eng-001.md")
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(ITEM)
        self.answerer = self.rt.waiting_answerer        # registered by the Runtime (AP2)

    def read(self):
        with open(self.path, "rb") as f:
            return f.read()

    def test_answer_over_http_and_list_updates(self):
        status, listing = self.request("GET", "/v1/waiting")
        self.assertEqual([i["id"] for i in listing["items"]], [ITEM_ID])   # now cached
        status, body = self.post(PATH, {"answer": "A", "expected_status": "open"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["answered_by"], "Mac")
        status, listing = self.request("GET", "/v1/waiting")
        self.assertEqual(listing["items"], [])                              # cache dropped
        item = waiting_reader.parse_item(self.read().decode())
        self.assertEqual((item.status, item.answer), ("answered", "A"))
        lines = [l for l in self.audit_lines() if l.get("event") == "waiting"]
        self.assertEqual([l["result"] for l in lines], ["received", "answering", "answered"])
        self.assertEqual(lines[1]["node"], "nMAC1CNTRL")

    def test_second_answer_conflicts(self):
        self.assertEqual(self.post(PATH, {"answer": "A"})[0], 200)
        self.as_node(IPHONE)
        status, body = self.post(PATH, {"answer": "B"})
        self.assertEqual((status, body["code"]), (409, "not_open"))

    def test_tell_session_over_http(self):
        status, body = self.post(PATH, {"answer": "B", "tell_session": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["tell"]["sent"], body)
        self.assertEqual(self.fake.inputs(), [("agent.prompt", {
            "target": "w1:p2", "text": "Owner answered %s: B" % ITEM_ID})])

    def test_tell_sensitive_refused_over_http(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(item_text(session="linux/term_ttt1"))
        status, body = self.post(PATH, {"answer": "B", "tell_session": True})
        self.assertEqual((status, body["tell"]["code"]), (200, "sensitive_pane"))
        self.assertEqual(self.fake.inputs(), [])

    def test_browser_origin_refused_and_logged(self):
        status, body = self.post(PATH, {"answer": "A"}, headers={"Origin": "https://example.com"})
        self.assertEqual((status, body), (403, {"error": "forbidden"}))
        self.assertEqual(self.read(), ITEM.encode())
        # FX1 (SR1 F1): the front door now refuses it before routing (`request.refused`); the
        # route's own refusal (`waiting`) stays as a second guard. Either line is fine.
        lines = [l for l in self.audit_lines()
                 if l.get("event") in ("waiting", "request.refused")]
        self.assertEqual(lines[-1]["code"], "browser_origin")

    def test_shape_checks(self):
        self.assertEqual(self.post(PATH, {"answer": "A"}, ctype="text/plain")[0], 415)
        self.assertEqual(self.post(PATH, {"answer": "A", "extra": 1}),
                         (400, {"error": "bad request", "field": "extra"}))
        self.assertEqual(self.post(PATH, ["A"])[0], 400)
        self.assertEqual(self.post(PATH, {"answer": "A" * 20000})[0], 413)
        self.assertEqual(self.request("GET", PATH)[0], 405)
        self.assertEqual(self.read(), ITEM.encode())

    def test_encoded_traversal_refused(self):
        for raw in ["..%2Feng-001", "%2e%2e", "%2E%2E%2F%2E%2E%2Fetc", "eng-001%00", "a%5Cb"]:
            status, body = self.post("/v1/waiting/%s/answer" % raw, {"answer": "A"})
            self.assertEqual((status, body.get("code")), (400, "bad_id"), raw)
        self.assertEqual(self.read(), ITEM.encode())

    def test_peer_server_refused(self):
        self.as_node(PEER)
        self.assertEqual(self.post(PATH, {"answer": "A"})[0], 403)
        self.assertEqual(self.read(), ITEM.encode())


if __name__ == "__main__":
    unittest.main()
