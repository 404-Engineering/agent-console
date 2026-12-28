import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import copy
import json
import os
import tempfile
import unittest

from console_bridge import herdr_client as hc
from console_bridge import state as st
from tests.fake_herdr import FakeHerdr

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "herdr")


def load_json(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return json.load(fh)


def load_text(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


class ClientCallTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeHerdr(load_json("snapshot.json"), {"w1:p1": "hello\n", "w2:p1": load_text("permission_bash.txt")})
        self.addCleanup(self.fake.close)
        self.client = hc.HerdrClient(self.fake.path, timeout=1.0)

    def test_ping(self):
        pong = self.client.ping()
        self.assertEqual(pong["type"], "pong")
        self.assertEqual(pong["version"], "0.9.5")
        self.assertEqual(pong["protocol"], 22)
        self.assertIn("health_check", pong["capabilities"])

    def test_snapshot(self):
        snap = self.client.snapshot()
        self.assertEqual(len(snap["panes"]), 4)
        self.assertEqual(snap["version"], "0.9.5")

    def test_agent_list_and_pane_list(self):
        self.assertEqual(len(self.client.agent_list()), 3)
        self.assertEqual(len(self.client.pane_list()), 4)

    def test_pane_read_with_source(self):
        read = self.client.pane_read("w1:p1", "detection")
        self.assertEqual(read["text"], "hello\n")
        self.assertEqual(self.fake.requests[-1][1]["source"], "detection")

    def test_pane_read_dash_source_is_normalised(self):
        self.client.pane_read("w1:p1", "recent-unwrapped", lines=5, fmt="ansi")
        params = self.fake.requests[-1][1]
        self.assertEqual(params["source"], "recent_unwrapped")
        self.assertEqual(params["lines"], 5)
        self.assertEqual(params["format"], "ansi")

    def test_pane_read_bad_source(self):
        with self.assertRaises(ValueError):
            self.client.pane_read("w1:p1", "bogus")

    def test_pane_process_info(self):
        info = self.client.pane_process_info("w1:p1")
        self.assertEqual(info["shell_pid"], 123)

    def test_error_response_raises(self):
        with self.assertRaises(hc.HerdrError) as cm:
            self.client.pane_read("w9:p9")
        self.assertEqual(cm.exception.code, "pane_not_found")

    def test_response_matched_by_id_ignores_other_ids(self):
        self.fake.noise_before_reply = True
        self.assertEqual(self.client.ping()["type"], "pong")

    def test_timeout(self):
        self.fake.silent_methods.add("ping")
        client = hc.HerdrClient(self.fake.path, timeout=0.3)
        with self.assertRaises(hc.HerdrTimeout):
            client.ping()

    def test_missing_socket(self):
        client = hc.HerdrClient(os.path.join(self.fake.dir, "nope.sock"), timeout=0.3)
        with self.assertRaises(hc.HerdrConnectionError):
            client.ping()

    def test_ids_are_unique_per_request(self):
        self.client.ping()
        self.client.ping()
        # the fake stores method+params only; check the id counter moved
        self.assertNotEqual(self.client._next_id(), self.client._next_id())


class ReadOnlyTests(unittest.TestCase):
    def test_no_input_or_lifecycle_methods_exposed(self):
        names = [n for n in dir(hc.HerdrClient) if not n.startswith("__")]
        for bad in ("send", "key", "input", "prompt", "close", "stop", "start", "split", "run", "kill", "type"):
            for n in names:
                if n == "_send":
                    continue                      # the private line writer
                self.assertNotIn(bad, n, "HerdrClient.%s looks like a write method" % n)

    def test_write_methods_refused_by_the_client(self):
        client = hc.HerdrClient("/nonexistent/x.sock")
        ls = hc._LineSocket(None)
        for method in ("pane.send_text", "pane.send_keys", "agent.prompt", "server.stop", "pane.close", "agent.start"):
            with self.assertRaises(ValueError):
                client._send(ls, "x", method, {})

    def test_read_methods_list(self):
        self.assertEqual(set(hc.READ_METHODS), {"ping", "session.snapshot", "agent.list", "pane.list",
                                                "pane.read", "pane.process_info", "events.subscribe"})


class StoreSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.store = hc.StateStore("linux", clock=lambda: self.t[0])
        self.snap = load_json("snapshot.json")

    def test_snapshot_fills_store_keyed_by_terminal(self):
        self.store.apply_snapshot(self.snap)
        self.assertEqual(len(self.store.sessions()), 4)
        s = self.store.session("term_aaa1")
        self.assertEqual(s.key, ("linux", "term_aaa1"))
        self.assertEqual(s.pane_id, "w1:p1")
        self.assertEqual(s.name, "pm")                      # from agent.list
        self.assertEqual(s.agent, "claude")
        self.assertEqual(s.state_change_seq, 5)
        self.assertEqual(s.agent_session, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(s.terminal_title, "Build the bridge")
        self.assertEqual(len(self.store.workspaces()), 3)

    def test_server_marked_reachable(self):
        self.store.apply_snapshot(self.snap)
        self.assertTrue(self.store.server.reachable)
        self.assertEqual(self.store.server.herdr_version, "0.9.5")
        self.assertEqual(self.store.server.protocol, 22)

    def test_pane_move_keeps_terminal_identity(self):
        self.store.apply_snapshot(self.snap)
        moved = copy.deepcopy(self.snap)
        moved["panes"][0]["pane_id"] = "w2:p5"
        moved["panes"][0]["workspace_id"] = "w2"
        moved["agents"][0]["pane_id"] = "w2:p5"
        moved["agents"][0]["workspace_id"] = "w2"
        self.store.apply_snapshot(moved)
        s = self.store.session("term_aaa1")
        self.assertEqual((s.pane_id, s.workspace_id), ("w2:p5", "w2"))
        self.assertEqual(self.store.terminal_for_pane("w2:p5"), "term_aaa1")
        self.assertEqual(len(self.store.sessions()), 4)

    def test_last_output_at_moves_only_when_revision_changes(self):
        self.store.apply_snapshot(self.snap)
        first = self.store.session("term_aaa1").last_output_at
        self.t[0] = 1100.0
        self.store.apply_snapshot(self.snap)
        self.assertEqual(self.store.session("term_aaa1").last_output_at, first)
        newer = copy.deepcopy(self.snap)
        newer["panes"][0]["revision"] = 11
        newer["agents"][0]["revision"] = 11
        self.t[0] = 1200.0
        self.store.apply_snapshot(newer)
        self.assertEqual(self.store.session("term_aaa1").last_output_at, 1200.0)

    def test_vanished_pane_is_gone_and_pruned_later(self):
        self.store.apply_snapshot(self.snap)
        less = copy.deepcopy(self.snap)
        less["panes"] = [p for p in less["panes"] if p["terminal_id"] != "term_aaa2"]
        less["agents"] = [a for a in less["agents"] if a["terminal_id"] != "term_aaa2"]
        self.t[0] = 1100.0
        self.store.apply_snapshot(less)
        self.assertTrue(self.store.session("term_aaa2").exited)
        d = {s.terminal_id: s for s in self.store.derive_all(now=1100.0)}
        self.assertEqual(d["term_aaa2"].state, st.GONE)
        self.t[0] = 1100.0 + 3601
        self.store.apply_snapshot(less)
        self.assertIsNone(self.store.session("term_aaa2"))

    def test_change_counter_and_changes_since(self):
        self.store.apply_snapshot(self.snap)
        n = self.store.counter
        self.assertGreater(n, 0)
        self.store.apply_snapshot(self.snap)                 # nothing changed
        self.assertEqual(self.store.counter, n)
        changed = copy.deepcopy(self.snap)
        changed["panes"][1]["agent_status"] = "working"
        changed["agents"][1]["agent_status"] = "working"
        self.store.apply_snapshot(changed)
        counter, sessions, removed = self.store.changes_since(n)
        self.assertGreater(counter, n)
        self.assertEqual([s.terminal_id for s in sessions], ["term_aaa2"])
        self.assertEqual(removed, [])

    def test_pruned_session_reported_as_removed(self):
        self.store.apply_snapshot(self.snap)
        less = copy.deepcopy(self.snap)
        less["panes"] = less["panes"][:1]
        less["agents"] = less["agents"][:1]
        self.store.apply_snapshot(less)
        n = self.store.counter
        self.t[0] += 4000
        self.store.apply_snapshot(less)
        _, _, removed = self.store.changes_since(n)
        self.assertIn(("linux", "term_aaa2"), removed)


class StoreEventTests(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.store = hc.StateStore("linux", clock=lambda: self.t[0])
        self.store.apply_snapshot(load_json("snapshot.json"))

    def test_status_changed_updates_store(self):
        n = self.store.counter
        action = self.store.apply_event("pane.agent_status_changed",
                                        {"agent": "claude", "agent_status": "blocked", "pane_id": "w1:p2", "workspace_id": "w1"})
        self.assertEqual(action, "refresh")
        self.assertEqual(self.store.session("term_aaa2").herdr_status, "blocked")
        self.assertGreater(self.store.counter, n)

    def test_status_change_away_from_blocked_clears_card(self):
        self.store.set_screen("term_bbb1", 7, {"kind": "permission"}, False)
        self.store.apply_event("pane.agent_status_changed", {"agent_status": "working", "pane_id": "w2:p1", "workspace_id": "w2"})
        self.assertIsNone(self.store.session("term_bbb1").prompt_card)

    def test_pane_exited_marks_gone(self):
        self.store.apply_event("pane.exited", {"pane_id": "w1:p2", "workspace_id": "w1"})
        self.assertTrue(self.store.session("term_aaa2").exited)
        states = {s.terminal_id: s.state for s in self.store.derive_all(now=1000.0)}
        self.assertEqual(states["term_aaa2"], st.GONE)

    def test_pane_closed_marks_gone(self):
        self.store.apply_event("pane.closed", {"pane_id": "w1:p1", "workspace_id": "w1"})
        self.assertTrue(self.store.session("term_aaa1").exited)

    def test_exited_clears_when_revision_moves(self):
        self.store.apply_event("pane.exited", {"pane_id": "w1:p2", "workspace_id": "w1"})
        snap = load_json("snapshot.json")
        snap["panes"][1]["revision"] = 99
        snap["agents"][1]["revision"] = 99
        self.store.apply_snapshot(snap)
        self.assertFalse(self.store.session("term_aaa2").exited)

    def test_pane_created_asks_for_resubscribe(self):
        self.assertEqual(self.store.apply_event("pane.created", {"pane": {"pane_id": "w1:p9"}}), "resubscribe")

    def test_focus_events_ignored(self):
        n = self.store.counter
        self.assertEqual(self.store.apply_event("pane.focused", {"pane_id": "w1:p1"}), "none")
        self.assertEqual(self.store.apply_event("pane.scroll_changed", {"pane_id": "w1:p1"}), "none")
        self.assertEqual(self.store.counter, n)

    def test_other_events_request_refresh(self):
        for name in ("workspace.created", "tab.closed", "pane.moved", "pane.updated", "layout.updated"):
            self.assertEqual(self.store.apply_event(name, {}), "refresh", name)

    def test_event_for_unknown_pane_is_harmless(self):
        self.assertEqual(self.store.apply_event("pane.agent_status_changed",
                                                {"agent_status": "idle", "pane_id": "w9:p9"}), "refresh")


class DerivedViewTests(unittest.TestCase):
    def setUp(self):
        self.t = [2000.0]
        self.store = hc.StateStore("linux", clock=lambda: self.t[0])
        self.store.apply_snapshot(load_json("snapshot.json"))

    def states(self, **kw):
        return {s.terminal_id: s for s in self.store.derive_all(**kw)}

    def test_basic_states(self):
        s = self.states(now=2000.0)
        self.assertEqual(s["term_aaa1"].state, st.WORKING)
        self.assertEqual(s["term_aaa2"].state, st.IDLE)
        self.assertEqual(s["term_bbb1"].state, st.WAITING)        # blocked, screen not parsed yet
        self.assertEqual(s["term_ccc1"].state, st.IDLE)           # plain shell, unknown status

    def test_permission_card_gives_blocked_approval(self):
        self.store.set_screen("term_bbb1", 7, {"kind": "permission"}, False)
        self.assertEqual(self.states(now=2000.0)["term_bbb1"].state, st.BLOCKED_APPROVAL)

    def test_stalled_uses_department_limit(self):
        s = self.states(now=2000.0 + 301, stall_limit_s=lambda sess: 300)
        self.assertEqual(s["term_aaa1"].state, st.STALLED)
        s = self.states(now=2000.0 + 301)
        self.assertEqual(s["term_aaa1"].state, st.WORKING)

    def test_waiting_item_hook(self):
        s = self.states(now=2000.0, open_waiting_item=lambda sess: sess.terminal_id == "term_aaa2")
        self.assertEqual(s["term_aaa2"].state, st.WAITING)
        self.assertFalse(s["term_aaa2"].may_be_waiting)

    def test_may_be_waiting_heuristic(self):
        self.store.set_screen("term_aaa2", 4, None, True)
        s = self.states(now=2000.0)["term_aaa2"]
        self.assertEqual((s.state, s.may_be_waiting), (st.WAITING, True))

    def test_duplicate_flag(self):
        snap = load_json("snapshot.json")
        snap["agents"][1]["agent_session"] = snap["agents"][0]["agent_session"]
        snap["panes"][1]["agent_session"] = snap["panes"][0]["agent_session"]
        self.store.apply_snapshot(snap)
        s = self.states(now=2000.0)
        self.assertTrue(s["term_aaa1"].duplicate)
        self.assertTrue(s["term_aaa2"].duplicate)
        self.assertFalse(s["term_bbb1"].duplicate)

    def test_stale_flag_when_unreachable(self):
        self.store.set_reachable(False)
        s = self.states(now=2060.0)["term_aaa1"]
        self.assertTrue(s.stale)
        self.assertEqual(s.stale_age_s, 60.0)

    def test_to_dict_is_json(self):
        s = self.states(now=2000.0)["term_aaa1"]
        d = json.loads(json.dumps(s.to_dict()))
        self.assertEqual(d["terminal_id"], "term_aaa1")
        self.assertEqual(d["state"], "working")
        self.assertIsNone(d["department_id"])


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.screens = {"w2:p1": load_text("permission_bash.txt"), "w1:p2": load_text("idle_question.txt"),
                        "w1:p1": load_text("working_output.txt")}
        self.fake = FakeHerdr(load_json("snapshot.json"), self.screens)
        self.addCleanup(self.fake.close)
        self.store = hc.StateStore("linux")
        self.client = hc.HerdrClient(self.fake.path, timeout=1.0)
        self.feed = hc.HerdrFeed(self.client, self.store, snapshot_interval=60, poll=0.05,
                                 backoff_initial=0.05, backoff_max=0.2)
        self.addCleanup(self.feed.stop)

    def subscribed(self, n=1):
        return self.fake.wait_for(lambda: len(self.fake.subscribers) >= n)

    def test_snapshot_then_subscribe(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.assertEqual(len(self.store.sessions()), 4)
        self.assertEqual(self.fake.methods()[0], "ping")
        subs = self.fake.subscription_params()[0]["subscriptions"]
        pane_subs = [s for s in subs if s["type"] == "pane.agent_status_changed"]
        self.assertEqual(sorted(s["pane_id"] for s in pane_subs), ["w1:p1", "w1:p2", "w2:p1", "w3:p1"])
        self.assertIn({"type": "pane.created"}, subs)
        self.assertEqual(self.store.server.herdr_version, "0.9.5")

    def test_snapshot_taken_after_subscription_too(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.assertTrue(self.fake.wait_for(lambda: self.fake.methods().count("session.snapshot") >= 2))

    def test_prompt_card_and_idle_question_from_screens(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_bbb1").prompt_card is not None))
        card = self.store.session("term_bbb1").prompt_card
        self.assertEqual(card["kind"], "permission")
        self.assertEqual(len(card["prompt_hash"]), 64)
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa2").idle_question_shaped))
        states = {s.terminal_id: s for s in self.store.derive_all()}
        self.assertEqual(states["term_bbb1"].state, st.BLOCKED_APPROVAL)
        self.assertEqual((states["term_aaa2"].state, states["term_aaa2"].may_be_waiting), (st.WAITING, True))
        self.assertEqual(states["term_aaa1"].state, st.WORKING)

    def test_status_event_updates_store(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.fake.snapshot["panes"][1]["agent_status"] = "working"
        self.fake.snapshot["agents"][1]["agent_status"] = "working"
        self.fake.push("pane.agent_status_changed", {"agent": "claude", "agent_status": "working",
                                                     "pane_id": "w1:p2", "workspace_id": "w1"})
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa2").herdr_status == "working"))

    def test_pane_exited_event_marks_gone(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        del self.fake.snapshot["panes"][1]
        del self.fake.snapshot["agents"][1]
        self.fake.push("pane.exited", {"pane_id": "w1:p2", "workspace_id": "w1"})
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa2").exited))

    def test_pane_closed_event_marks_gone(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.fake.push("pane.closed", {"pane_id": "w2:p1", "workspace_id": "w2"})
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_bbb1").exited))

    def test_workspace_event_triggers_resnapshot(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.assertTrue(self.fake.wait_for(lambda: self.fake.methods().count("session.snapshot") >= 2))
        before = self.fake.methods().count("session.snapshot")
        self.fake.snapshot["workspaces"][0]["label"] = "renamed"
        self.fake.push("workspace.renamed", {"workspace_id": "w1", "label": "renamed"})
        self.assertTrue(self.fake.wait_for(lambda: self.fake.methods().count("session.snapshot") > before))
        self.assertTrue(self.fake.wait_for(lambda: {w.workspace_id: w.label for w in self.store.workspaces()}["w1"] == "renamed"))

    def test_new_pane_resubscribes_with_it(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        new_pane = copy.deepcopy(self.fake.snapshot["panes"][1])
        new_pane.update(pane_id="w1:p3", terminal_id="term_aaa3")
        new_pane.pop("agent_session")
        self.fake.snapshot["panes"].append(new_pane)
        self.fake.push("pane.created", {"pane": new_pane})
        self.assertTrue(self.fake.wait_for(lambda: len(self.fake.subscription_params()) >= 2))
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa3") is not None))
        last = self.fake.subscription_params()[-1]["subscriptions"]
        self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p3"}, last)

    def test_events_lost_triggers_resnapshot_and_resubscribe(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        snaps = self.fake.methods().count("session.snapshot")
        self.fake.snapshot["panes"][1]["agent_status"] = "blocked"
        self.fake.snapshot["agents"][1]["agent_status"] = "blocked"
        self.fake.send_events_lost()
        self.assertTrue(self.fake.wait_for(lambda: len(self.fake.subscription_params()) >= 2))
        self.assertTrue(self.fake.wait_for(lambda: self.fake.methods().count("session.snapshot") > snaps))
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa2").herdr_status == "blocked"))
        self.assertEqual(self.store.events_lost_count, 1)
        self.assertTrue(self.store.server.reachable)

    def test_reconnect_after_server_drops(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.fake.kill()
        self.assertTrue(self.fake.wait_for(lambda: not self.store.server.reachable))
        states = self.store.derive_all()
        self.assertTrue(all(s.stale for s in states))
        self.fake.snapshot["panes"][1]["agent_status"] = "working"
        self.fake.snapshot["agents"][1]["agent_status"] = "working"
        self.fake.start()
        self.assertTrue(self.fake.wait_for(lambda: self.store.server.reachable, 8))
        self.assertTrue(self.fake.wait_for(lambda: self.store.session("term_aaa2").herdr_status == "working"))
        self.assertTrue(self.subscribed())
        self.assertFalse(any(s.stale for s in self.store.derive_all()))

    def test_starts_while_herdr_is_down(self):
        self.fake.kill()
        self.feed.start()
        self.assertTrue(self.fake.wait_for(lambda: self.feed.last_error is not None))
        self.assertFalse(self.store.server.reachable)
        self.fake.start()
        self.assertTrue(self.fake.wait_for(lambda: self.store.server.reachable, 8))

    def test_subscribe_error_does_not_mark_unreachable(self):
        self.fake.subscribe_errors = ["invalid_request"]
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.assertTrue(self.store.server.reachable)
        self.assertEqual(len(self.fake.subscription_params()), 2)

    def test_stop_is_clean(self):
        self.feed.start()
        self.assertTrue(self.subscribed())
        self.feed.stop()
        self.assertFalse(self.feed._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
