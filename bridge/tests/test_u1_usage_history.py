"""U1: usage history recording, trimming, downsampling and the /v1/usage/history route."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import shutil
import tempfile
import unittest

from console_bridge import usage_history as uh
from console_bridge import watcher as watcher_mod
from console_bridge.alerts import AlertStore
from console_bridge.readers import usage as usage_mod
from tests import test_ap2_integration as ap2
from tests.test_watcher import FakeNotifier

NOW = 1_800_000_000.0


def status(t, five=10.0, week=20.0, now=None, stale_after=1800):
    """A UsageStatus from a reading taken at `t`, judged at `now` (default: just after t)."""
    now = t + 5 if now is None else now
    r = usage_mod.UsageReading(t, five, week, None, None, "test")
    age = now - t
    hit = usage_mod.floors_reached(r)
    if age > stale_after:
        return usage_mod.UsageStatus("stale", r, age, hit, False)
    return usage_mod.UsageStatus("ok", r, age, hit, bool(hit))


def lines(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def put(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="u1-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.hp = os.path.join(self.dir, "usage-history.jsonl")
        self.ep = os.path.join(self.dir, "usage-events.jsonl")

    def make(self, **kw):
        return uh.UsageHistory(self.hp, self.ep, **kw)


class RecordTest(Base):
    def test_dedup_by_taken_at(self):
        h = self.make()
        h.record(status(NOW), NOW + 5)
        h.record(status(NOW), NOW + 20)
        h.record(status(NOW + 30, five=11.0), NOW + 35)
        rows = lines(self.hp)
        self.assertEqual([r["t"] for r in rows], [NOW, NOW + 30])
        self.assertEqual(set(rows[0]), {"t", "five_hour_pct", "weekly_pct",
                                        "five_hour_resets_at", "weekly_resets_at"})

    def test_dedup_survives_restart(self):
        self.make().record(status(NOW), NOW + 5)
        self.make().record(status(NOW), NOW + 20)
        self.assertEqual(len(lines(self.hp)), 1)

    def test_no_reading_no_line(self):
        h = self.make()
        h.record(None, NOW)
        h.record(usage_mod.UsageStatus("no_source", None, None, (), False, "x"), NOW)
        self.assertFalse(os.path.exists(self.hp))
        self.assertFalse(os.path.exists(self.ep))

    def test_each_transition_kind_once(self):
        h = self.make()
        h.record(status(NOW, week=90.0), NOW + 5, "set")
        h.record(status(NOW + 15, week=91.0), NOW + 20, None)     # still at floor: nothing
        h.record(status(NOW + 30, five=85.0, week=91.0), NOW + 35, "updated")
        h.record(status(NOW + 45, five=10.0, week=20.0), NOW + 50, "cleared")
        h.record(status(NOW + 60, five=10.0, week=20.0), NOW + 65, None)
        ev = [(e["kind"], e["floor"]) for e in lines(self.ep)]
        self.assertEqual(ev, [
            ("floor_reached", "weekly"), ("pause_set", None),
            ("floor_reached", "five_hour"),
            ("floor_cleared", "weekly"), ("floor_cleared", "five_hour"), ("pause_cleared", None)])
        first = lines(self.ep)[0]
        self.assertEqual(set(first), {"t", "kind", "floor", "five_hour_pct", "weekly_pct"})
        self.assertEqual((first["t"], first["weekly_pct"]), (NOW + 5, 90.0))

    def test_stale_reading_makes_no_floor_event(self):
        h = self.make()
        h.record(status(NOW, week=90.0), NOW + 5)
        h.record(status(NOW, week=20.0, now=NOW + 7200), NOW + 7200)   # stale: unknown, not cleared
        self.assertEqual([e["kind"] for e in lines(self.ep)], ["floor_reached"])

    def test_pause_events_need_a_real_transition(self):
        h = self.make()
        h.record(status(NOW), NOW + 5, "cleared")        # nothing was set: no event
        h.record(status(NOW + 15), NOW + 20, "updated")
        self.assertFalse(os.path.exists(self.ep))

    def test_no_event_invented_on_restart(self):
        h = self.make()
        h.record(status(NOW, week=90.0), NOW + 5, "set")
        before = lines(self.ep)
        h2 = self.make()
        h2.record(status(NOW + 15, week=90.0), NOW + 20, None)    # still at the floor
        h2.record(status(NOW + 30, week=90.0), NOW + 35, None)
        self.assertEqual(lines(self.ep), before)
        h2.record(status(NOW + 45, week=10.0), NOW + 50, "cleared")
        self.assertEqual([e["kind"] for e in lines(self.ep)[2:]], ["floor_cleared", "pause_cleared"])

    def test_restart_after_cleared_then_at_floor_gives_reached(self):
        h = self.make()
        h.record(status(NOW, week=90.0), NOW + 5)
        h.record(status(NOW + 15, week=10.0), NOW + 20)
        h2 = self.make()
        h2.record(status(NOW + 30, week=90.0), NOW + 35)
        self.assertEqual([e["kind"] for e in lines(self.ep)],
                         ["floor_reached", "floor_cleared", "floor_reached"])

    def test_write_failure_never_raises(self):
        blocker = os.path.join(self.dir, "file")
        open(blocker, "w").close()
        h = uh.UsageHistory(os.path.join(blocker, "h.jsonl"), os.path.join(blocker, "e.jsonl"))
        h.record(status(NOW, week=90.0), NOW + 5, "set")

    def test_partial_last_line_is_not_glued(self):
        with open(self.hp, "w") as f:
            f.write(json.dumps({"t": NOW - 100, "five_hour_pct": 1, "weekly_pct": 2}) + '\n{"t": 17')
        h = self.make()
        h.record(status(NOW), NOW + 5)
        body = h.read(NOW + 10, 24)
        self.assertEqual([r["t"] for r in body["readings"]], [NOW - 100, NOW])
        self.assertEqual(body["skipped_lines"], 0)     # the first record() trimmed the partial line away


class TrimTest(Base):
    def test_trim_to_seven_days_at_most_hourly(self):
        old = NOW - 8 * 86400
        with open(self.hp, "w") as f:
            f.write(json.dumps({"t": old, "five_hour_pct": 1, "weekly_pct": 1}) + "\n")
            f.write("garbage\n")
            f.write(json.dumps({"t": NOW - 86400, "five_hour_pct": 2, "weekly_pct": 2}) + "\n")
        put(self.ep, [
            {"t": old, "kind": "pause_set", "floor": None, "five_hour_pct": 1, "weekly_pct": 1},
            {"t": NOW - 5, "kind": "pause_cleared", "floor": None, "five_hour_pct": 1, "weekly_pct": 1}])
        h = self.make()
        h.record(status(NOW), NOW + 5)
        self.assertEqual([r["t"] for r in lines(self.hp)], [NOW - 86400, NOW])
        self.assertEqual([e["t"] for e in lines(self.ep)], [NOW - 5])
        # within the hour: no second trim, so a line that has aged out stays
        with open(self.hp, "a") as f:
            f.write(json.dumps({"t": NOW - 9 * 86400, "five_hour_pct": 1, "weekly_pct": 1}) + "\n")
        h.record(status(NOW + 30), NOW + 3000)
        self.assertEqual(len(lines(self.hp)), 4)
        # after the hour: trimmed again
        h.record(status(NOW + 60), NOW + 3700)
        self.assertEqual([r["t"] for r in lines(self.hp)], [NOW - 86400, NOW, NOW + 30, NOW + 60])
        self.assertEqual([x for x in os.listdir(self.dir) if x.startswith(".usage-trim")], [])


class ReadTest(Base):
    def test_corrupt_lines_skipped_and_counted(self):
        good = {"t": NOW - 10, "five_hour_pct": 5, "weekly_pct": 6}
        with open(self.hp, "wb") as f:
            f.write(b"not json\n" + json.dumps(good).encode() + b"\n[1,2]\n"
                    b'{"t": "x"}\n\xff\xfe\n{"t": 1')
        with open(self.ep, "w") as f:
            f.write('{"t": 1, "kind": "bogus"}\n')
        body = uh.read_history(self.hp, self.ep, NOW, 24)
        self.assertEqual(len(body["readings"]), 1)
        self.assertEqual(body["skipped_lines"], 6)
        self.assertEqual(body["events"], [])

    def test_missing_files(self):
        body = uh.read_history(self.hp, self.ep, NOW, 24)
        self.assertEqual(body, {"generated_at": NOW, "hours": 24, "readings": [],
                                "events": [], "skipped_lines": 0})

    def test_window_and_sort(self):
        put(self.hp, [{"t": t, "five_hour_pct": 1, "weekly_pct": None}
                      for t in (NOW - 100, NOW - 5 * 3600, NOW - 2 * 3600)])
        self.assertEqual([r["t"] for r in uh.read_history(self.hp, self.ep, NOW, 3)["readings"]],
                         [NOW - 2 * 3600, NOW - 100])
        self.assertEqual(len(uh.read_history(self.hp, self.ep, NOW, 6)["readings"]), 3)

    def test_downsample_to_500_keeps_last_of_bucket(self):
        put(self.hp, [{"t": NOW - 86400 + i * 43.2, "five_hour_pct": i, "weekly_pct": 1}
                      for i in range(2000)])
        out = uh.read_history(self.hp, self.ep, NOW, 24)["readings"]
        self.assertLessEqual(len(out), 500)
        self.assertGreater(len(out), 400)
        self.assertEqual(out[-1]["five_hour_pct"], 1999)           # the newest survives
        self.assertEqual([r["t"] for r in out], sorted(r["t"] for r in out))

    def test_events_not_downsampled(self):
        put(self.ep, [{"t": NOW - 1000 + i, "kind": "pause_set", "floor": None,
                       "five_hour_pct": None, "weekly_pct": None} for i in range(700)])
        self.assertEqual(len(uh.read_history(self.hp, self.ep, NOW, 24)["events"]), 700)

    def test_downsample_function_small_input_untouched(self):
        rows = [{"t": float(i)} for i in range(10)]
        self.assertEqual(uh.downsample(rows, 0.0, 10.0), rows)


class WatcherWiringTest(Base):
    def test_tick_records_and_sees_pause_changes(self):
        store = AlertStore(os.path.join(self.dir, "alerts.json"))
        flag = usage_mod.PauseFlag(os.path.join(self.dir, "usage-pause"))
        w = watcher_mod.Watcher("linux", store, FakeNotifier(), settle_s=0, pause_flag=flag,
                                usage_history=self.make())
        w.tick(watcher_mod.Snapshot("linux", usage=status(NOW, week=90.0)), NOW + 5)
        w.tick(watcher_mod.Snapshot("linux", usage=status(NOW + 15, week=10.0)), NOW + 20)
        self.assertEqual([e["kind"] for e in lines(self.ep)],
                         ["floor_reached", "pause_set", "floor_cleared", "pause_cleared"])
        self.assertEqual(len(lines(self.hp)), 2)


class RouteTest(ap2.Base, unittest.TestCase):
    READ_ONLY = True

    def test_route_over_http(self):
        self.rt.tick_once(ap2.NOW)
        code, body = self.get("/v1/usage/history")
        self.assertEqual(code, 200)
        self.assertEqual(set(body), {"generated_at", "hours", "readings", "events", "skipped_lines"})
        self.assertEqual(body["hours"], 24)
        self.assertEqual(body["readings"], [{"t": ap2.NOW - 60, "five_hour_pct": 19.0, "weekly_pct": 25.0}])
        self.assertEqual(body["events"], [])
        self.assertEqual(body["skipped_lines"], 0)
        self.assertEqual(self.get("/v1/usage/history?hours=168")[1]["hours"], 168)
        self.assertEqual(self.get("/v1/usage/history?hours=1")[1]["hours"], 1)

    def test_hours_bounds(self):
        for bad in ("0", "169", "-1", "abc", "1.5"):
            code, body = self.get("/v1/usage/history?hours=" + bad)
            self.assertEqual(code, 400, bad)
            self.assertEqual(body["field"], "hours")

    def test_events_shown_and_files_are_in_temp(self):
        self.assertTrue(self.rt.usage_history_path.startswith(self.tmp))
        put(self.rt.usage_events_path, [{"t": ap2.NOW - 30, "kind": "floor_reached", "floor": "weekly",
                                         "five_hour_pct": 1.0, "weekly_pct": 90.0}])
        code, body = self.get("/v1/usage/history?hours=1")
        self.assertEqual(body["events"][0]["kind"], "floor_reached")


if __name__ == "__main__":
    unittest.main()
