"""PC1: POST /v1/pending/<id>/cancel over HTTP (127.0.0.1 port 0, fake whois, fake herdr,
fake lifecycle runner). Cancel only removes: nothing is sent, the lifecycle handler never runs."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
from unittest import mock

from console_bridge import control

from tests import test_control_routes as trc
from tests.test_control import PERM_HASH
from tests.test_control_routes import IPHONE, RoutesCase, write, write_routes
from tests.test_routes_lifecycle import DEPT_JSON as LC_DEPTS, HOME, Runner
from tests.test_server import MAC


def cancel_path(pid):
    return "/v1/pending/%s/cancel" % pid


class CancelTest(RoutesCase):
    def keys_pending(self, terminal_id="term_aaa2"):
        status, body = self.post("/v1/input/keys", {"terminal_id": terminal_id, "keys": ["esc"]})
        self.assertEqual(status, 202, body)
        return body["pending"]

    def approve_pending(self):
        status, body = self.post("/v1/approve", {"terminal_id": "term_bbb1", "option": "1",
                                                 "prompt_hash": PERM_HASH})
        self.assertEqual(status, 202, body)
        return body["pending"]

    def listed(self):
        status, body = self.request("GET", "/v1/pending")
        self.assertEqual(status, 200)
        return [p["id"] for p in body["pending"]]

    def test_cancel_then_confirm_sends_nothing(self):
        for make in (self.keys_pending, self.approve_pending):
            with self.subTest(kind=make.__name__):
                p = make()
                status, body = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
                self.assertEqual((status, body), (200, {"cancelled": True, "pending_id": p["id"]}))
                self.assertNotIn(p["id"], self.listed())
                status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
                self.assertEqual((status, body["code"]), (404, "no_such_pending"))
                # a second cancel: 404, worded as confirm's
                status, body = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
                self.assertEqual((status, body), (404, {"error": "refused", "code": "no_such_pending",
                                                        "message": "no such pending action"}))
        self.assertEqual(self.fake.inputs(), [])

    def test_other_node_gets_404_and_owner_can_still_confirm(self):
        p = self.approve_pending()
        self.as_node(IPHONE)
        status, other = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
        status2, unknown = self.post(cancel_path("A" * 32), {"hash": p["hash"]})
        self.assertEqual((status, status2), (404, 404))
        self.assertEqual(other, unknown)                    # not revealed
        self.as_node(MAC)
        self.assertEqual(self.listed(), [p["id"]])
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.inputs(), [("pane.send_keys", {"pane_id": "w2:p1", "keys": ["1"]})])

    def test_wrong_hash_leaves_pending(self):
        p = self.keys_pending()
        status, body = self.post(cancel_path(p["id"]), {"hash": "0" * 64})
        self.assertEqual((status, body["code"]), (409, "hash_mismatch"))
        self.assertEqual(self.listed(), [p["id"]])
        # still usable: the owner confirms it
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"]})
        self.assertEqual(status, 200, body)

    def test_wrong_hash_pending_still_expires(self):
        p = self.keys_pending()
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": "x"})[0], 409)
        self.clock.t += 60.5
        self.assertEqual(self.listed(), [])

    def test_expired_gives_410_and_is_swept(self):
        p = self.keys_pending()
        self.clock.t += 60.5
        status, body = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
        self.assertEqual((status, body["code"]), (410, "expired"))
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]})[0], 404)
        results = [l["result"] for l in self.audit_lines() if l.get("pending_id") == p["id"]]
        self.assertIn("expired", results)
        self.assertNotIn("cancelled", results)
        self.assertEqual(self.fake.inputs(), [])

    def test_audit_line_written_before_removal(self):
        p = self.keys_pending()
        ctl = self.rt.controller
        seen = []
        real = ctl.audit.append

        def spy(rec):
            seen.append((rec.get("result"), rec.get("pending_id") in ctl._pending))
            return real(rec)
        with mock.patch.object(ctl.audit, "append", side_effect=spy):
            status, _ = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
        self.assertEqual(status, 200)
        self.assertIn(("cancelled", True), seen)            # pending still there when written
        line = [l for l in self.audit_lines() if l.get("result") == "cancelled"][0]
        for k, v in (("event", "control"), ("action", "cancel"), ("pending_id", p["id"]),
                     ("device", "Mac"), ("node", MAC), ("server", "linux"),
                     ("terminal_id", "term_aaa2"), ("pending_action", "keys"), ("tier", "2"),
                     ("keys", ["esc"])):
            self.assertEqual(line.get(k), v, k)
        self.assertIn("user", line)
        self.assertIn("department_id", line)

    def test_audit_down_means_nothing_removed(self):
        p = self.keys_pending()
        ctl = self.rt.controller
        with mock.patch.object(ctl.audit, "append", side_effect=OSError("disk")):
            self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]}),
                             (503, {"error": "unavailable"}))
        self.assertEqual(self.listed(), [p["id"]])

    def test_cancel_frees_a_slot(self):
        ps = [self.keys_pending() for _ in range(control.MAX_PENDING_PER_DEVICE)]
        status, body = self.post("/v1/input/keys", {"terminal_id": "term_aaa2", "keys": ["esc"]})
        self.assertEqual((status, body["code"]), (429, "too_many_pending"))
        self.assertEqual(self.post(cancel_path(ps[3]["id"]), {"hash": ps[3]["hash"]})[0], 200)
        self.keys_pending()                                  # the 11th is accepted
        self.assertEqual(self.fake.inputs(), [])

    def test_cancel_is_not_rate_limited(self):
        p = self.keys_pending()
        for _ in range(control.INPUTS_PER_MIN + 5):
            self.assertEqual(self.post(cancel_path(p["id"]), {"hash": "0" * 64})[0], 409)
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]})[0], 200)
        self.keys_pending()                                  # inputs left: 30 - 2 used

    def test_body_and_id_rules(self):
        p = self.keys_pending()
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"], "id": p["id"]}),
                         (400, {"error": "bad request", "field": "id"}))
        self.assertEqual(self.post(cancel_path(p["id"]), {})[1]["code"], "bad_request")
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": 5})[0], 400)
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]}, ctype="text/plain")[0], 415)
        for bad in ("x%20y", "..", "%2E%2E", "a" * 65, "x%3By"):
            with self.subTest(id=bad):
                status, body = self.post(cancel_path(bad), {"hash": p["hash"]})
                self.assertEqual((status, body["code"]), (404, "no_such_pending"))
        h = {"Origin": "https://example.com"}
        self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]}, headers=h),
                         (403, {"error": "forbidden"}))
        self.assertEqual(self.request("GET", cancel_path(p["id"]))[0], 405)
        self.assertEqual(self.listed(), [p["id"]])

    def test_peers_and_strangers_refused(self):
        p = self.keys_pending()
        from tests.test_server import OWNER, PEER
        for node, user, tags in [(PEER, "tagged-devices", ("tag:agent-server",)),
                                 ("nOTHER1CNTRL", OWNER, ()), (MAC, "someone@example.com", ())]:
            self.as_node(node, user, tags)
            with self.subTest(node=node, user=user):
                self.assertEqual(self.post(cancel_path(p["id"]), {"hash": p["hash"]}),
                                 (403, {"error": "forbidden"}))
        self.as_node(MAC)
        self.assertEqual(self.listed(), [p["id"]])

    def test_route_listed_with_write_routes(self):
        self.assertIn(("POST", "/v1/pending/<id>/cancel"), write_routes(self.rt.app.router))


class LifecycleCancelTest(RoutesCase):
    def runtime_kwargs(self):
        self.runner = Runner()
        return {"lifecycle_runner": self.runner, "lifecycle_home": HOME,
                "lifecycle_push_async": False}

    def setUp(self):
        super().setUp()
        write(self.config.departments_path, json.dumps(LC_DEPTS))
        for name in ("workshop", "research", "sensitive", "ops"):
            os.makedirs(os.path.join(self.config.agents_root, name), exist_ok=True)

    def test_lifecycle_pendings_cancel_without_running(self):
        lc = self.rt.lifecycle
        with mock.patch.object(lc, "confirmed", side_effect=AssertionError("must not run")) as conf:
            for path, tier in (("/v1/departments/ops/start", "3"), ("/v1/departments/sensitive/stop", "3T"),
                               ("/v1/sessions/term_aaa2/stop", "2")):
                with self.subTest(path=path):
                    status, body = self.post(path, {})
                    self.assertEqual(status, 202, body)
                    p = body["pending"]
                    self.assertEqual(p["tier"], tier)
                    # no 5 s wait for a 3T cancel
                    status, body = self.post(cancel_path(p["id"]), {"hash": p["hash"]})
                    self.assertEqual((status, body), (200, {"cancelled": True, "pending_id": p["id"]}))
        self.assertEqual(conf.call_count, 0)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.fake.inputs(), [])
        self.assertEqual(self.notifier.sent, [])
        status, listing = self.request("GET", "/v1/pending")
        self.assertEqual(listing["total"], 0)
        cancelled = [l for l in self.audit_lines() if l.get("result") == "cancelled"]
        self.assertEqual([l["pending_action"] for l in cancelled],
                         ["department_start", "department_stop", "session_stop"])
        self.assertTrue(all("argv_hash" in l for l in cancelled[:2]))


class ReadOnlyCancelTest(RoutesCase):
    def setUp(self):
        real = trc.make_config
        with mock.patch.object(trc, "make_config",
                               lambda t, **kw: real(t, **dict(kw, read_only=True))):
            super().setUp()

    def test_route_absent(self):
        self.assertIsNone(self.rt.controller)
        self.assertEqual(write_routes(self.rt.app.router), [])
        self.assertEqual(self.post(cancel_path("A" * 32), {"hash": "0" * 64}),
                         (404, {"error": "not found"}))
        self.assertEqual(self.fake.inputs(), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
