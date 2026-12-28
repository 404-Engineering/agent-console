import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

from console_bridge import peers
from console_bridge.alerts import AlertStore
from console_bridge.peers import PeerConfigError, PeerMonitor, parse_peer_config, peer_condition
from console_bridge.readers.jobs import CalendarEntry, Job, Schedule
from console_bridge.watcher import Snapshot, Watcher

T0 = 1_000_000.0
MIN = 60


class ConfigTests(unittest.TestCase):
    def test_empty_config_means_no_peers(self):
        c = parse_peer_config({})
        self.assertEqual(c.health_urls, {})
        self.assertFalse(c.mac_sleep_is_normal)

    def test_vpn_and_localhost_urls_accepted(self):
        c = parse_peer_config({"peer_health_urls": {"mac": "http://100.100.100.2:8765/health",
                                                     "x": "http://127.0.0.1:1/health",
                                                     "y": "https://mac.example-vpn.ts.net/health"},
                               "mac_sleep_is_normal": True})
        self.assertEqual(sorted(c.health_urls), ["mac", "x", "y"])
        self.assertTrue(c.mac_sleep_is_normal)

    def test_off_vpn_urls_refused(self):
        for url in ("http://192.168.1.5/health", "http://8.8.8.8/health", "http://example.com/health",
                    "ftp://100.100.100.2/x", "http://0.0.0.0/health", 5):
            with self.assertRaises(PeerConfigError, msg=str(url)):
                parse_peer_config({"peer_health_urls": {"mac": url}})

    def test_bad_types(self):
        with self.assertRaises(PeerConfigError):
            parse_peer_config({"peer_health_urls": ["x"]})
        with self.assertRaises(PeerConfigError):
            parse_peer_config({"mac_sleep_is_normal": "yes"})


class FakeResp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class HttpCheckTests(unittest.TestCase):
    def test_2xx_is_up(self):
        seen = {}

        def opener(req, timeout):
            seen["url"], seen["timeout"] = req.full_url, timeout
            return FakeResp(200)
        self.assertTrue(peers.http_health_check("http://100.100.100.2/health", 2.5, opener))
        self.assertEqual(seen, {"url": "http://100.100.100.2/health", "timeout": 2.5})

    def test_errors_and_bad_status_are_down(self):
        def refused(req, timeout):
            raise urllib.error.URLError("refused")

        def timeout_(req, timeout):
            raise TimeoutError()

        def broken(req, timeout):
            raise RuntimeError("odd")
        self.assertFalse(peers.http_health_check("http://127.0.0.1:1/h", urlopen=refused))
        self.assertFalse(peers.http_health_check("http://127.0.0.1:1/h", urlopen=timeout_))
        self.assertFalse(peers.http_health_check("http://127.0.0.1:1/h", urlopen=broken))
        self.assertFalse(peers.http_health_check("http://127.0.0.1:1/h", urlopen=lambda r, timeout: FakeResp(503)))


class RuleTests(unittest.TestCase):
    def test_unknown_before_first_poll(self):
        c = peer_condition("mac", None, False, T0)
        self.assertEqual((c.status, c.alert), ("unknown", False))

    def test_up(self):
        self.assertEqual(peer_condition("mac", None, True, T0).status, "up")

    def test_down_at_exactly_five_minutes_not_before(self):
        c = peer_condition("mac", T0, True, T0 + 5 * MIN - 1)
        self.assertEqual((c.status, c.alert), ("unreachable", False))
        c = peer_condition("mac", T0, True, T0 + 5 * MIN)
        self.assertEqual((c.status, c.alert), ("down", True))
        self.assertIn("5 min", c.text)

    def test_mac_asleep_is_not_pushed(self):
        c = peer_condition("mac", T0, True, T0 + 3600, sleep_is_normal=True)
        self.assertEqual((c.status, c.alert), ("asleep", False))

    def test_asleep_exception_job_due(self):
        c = peer_condition("mac", T0, True, T0 + 3600, sleep_is_normal=True, mac_job_due=True)
        self.assertEqual((c.status, c.alert), ("down", True))
        self.assertIn("job is due", c.text)

    def test_asleep_exception_work_queued_over_12h(self):
        now = T0 + 13 * 3600
        c = peer_condition("mac", T0, True, now, sleep_is_normal=True, mac_queued_since=now - 12 * 3600)
        self.assertEqual(c.status, "asleep")                   # exactly 12 h is not yet "more than"
        c = peer_condition("mac", T0, True, now, sleep_is_normal=True, mac_queued_since=now - 12 * 3600 - 1)
        self.assertEqual((c.status, c.alert), ("down", True))
        c = peer_condition("mac", T0, True, now, sleep_is_normal=True, mac_queued_since=now - 3600)
        self.assertEqual(c.status, "asleep")

    def test_exceptions_still_wait_for_five_minutes(self):
        c = peer_condition("mac", T0, True, T0 + 60, sleep_is_normal=True, mac_job_due=True)
        self.assertEqual((c.status, c.alert), ("unreachable", False))

    def test_sleep_flag_off_means_normal_server_down(self):
        c = peer_condition("mac", T0, True, T0 + 3600, sleep_is_normal=False)
        self.assertTrue(c.alert)


class MonitorTests(unittest.TestCase):
    def test_poll_tracks_down_since_and_recovery(self):
        answers = {"http://a": False}
        m = PeerMonitor({"mac": "http://a"}, check=lambda u: answers[u])
        self.assertEqual(m.conditions(T0)[0].status, "unknown")
        m.poll(T0)
        m.poll(T0 + 100)                    # still down: the clock must not restart
        self.assertEqual(m.conditions(T0 + 299)[0].status, "unreachable")
        self.assertTrue(m.conditions(T0 + 300)[0].alert)
        answers["http://a"] = True
        m.poll(T0 + 310)
        self.assertEqual(m.conditions(T0 + 310)[0].status, "up")
        answers["http://a"] = False
        m.poll(T0 + 320)                    # a new outage starts a new clock
        self.assertFalse(m.conditions(T0 + 320 + 299)[0].alert)

    def test_monitor_applies_mac_sleep_rule_only_to_mac(self):
        m = PeerMonitor({"mac": "u1", "linux": "u2"}, check=lambda u: False, mac_sleep_is_normal=True)
        m.poll(T0)
        by = {c.peer: c for c in m.conditions(T0 + 600)}
        self.assertEqual(by["mac"].status, "asleep")
        self.assertEqual(by["linux"].status, "down")


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, server, title, priority, text, now=None):
        self.sent.append((server, title, priority, text))
        return True


class WatcherIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AlertStore(os.path.join(self.tmp.name, "a.json"))
        self.notifier = Notifier()
        self.w = Watcher("linux", self.store, self.notifier)
        self.up = True
        self.m = PeerMonitor({"mac": "u"}, check=lambda u: self.up)

    def tick(self, now, **kw):
        self.m.poll(now)
        return self.w.tick(Snapshot("linux", peers=self.m.conditions(now, **kw)), now)

    def test_down_for_five_minutes_pushes_urgent_once_then_recovers_quietly(self):
        self.tick(T0)
        self.up = False
        self.tick(T0 + 10)
        self.tick(T0 + 10 + 299)
        self.assertEqual(self.store.open_alerts(), [])
        self.tick(T0 + 10 + 300)
        a = self.store.open_alerts()
        self.assertEqual([(x.kind, x.subject, x.severity) for x in a], [("server_down", "mac", "urgent")])
        self.tick(T0 + 10 + 300 + 31)               # past the settle time: pushed
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(self.notifier.sent[0][2], "urgent")
        self.tick(T0 + 10 + 300 + 100)
        self.assertEqual(len(self.notifier.sent), 1)    # not pushed again
        self.up = True
        self.tick(T0 + 1000)
        self.assertEqual(self.store.open_alerts(), [])
        self.assertEqual(len(self.notifier.sent), 1)    # recovery is not pushed

    def test_unknown_peer_keeps_an_open_alert(self):
        self.store.open("linux", "server_down", "mac", "urgent", T0, "x")
        self.w.tick(Snapshot("linux", peers=PeerMonitor({"mac": "u"}).conditions(T0)), T0 + 1)
        self.assertEqual(len(self.store.open_alerts()), 1)

    def test_mac_asleep_never_pushes(self):
        m = PeerMonitor({"mac": "u"}, check=lambda u: False, mac_sleep_is_normal=True)
        for t in range(0, 20 * 3600, 600):
            m.poll(T0 + t)
            self.w.tick(Snapshot("linux", peers=m.conditions(T0 + t)), T0 + t)
        self.assertEqual(self.store.open_alerts(), [])
        self.assertEqual(self.notifier.sent, [])


class JobDueHelper(unittest.TestCase):
    def test_any_job_due_window(self):
        ny = timezone(timedelta(hours=-5))
        job = Job("j", "launchd", Schedule("UTC", (CalendarEntry(14, 35, None),)), None)
        base = datetime(2026, 12, 18, 14, 35, tzinfo=timezone.utc)
        self.assertTrue(peers.any_job_due([job], base + timedelta(minutes=5)))
        self.assertTrue(peers.any_job_due([job], base - timedelta(minutes=10)))
        self.assertFalse(peers.any_job_due([job], base + timedelta(hours=2)))
        self.assertFalse(peers.any_job_due([Job("s", "session-cron", None, None)], base))
        self.assertTrue(ny)


if __name__ == "__main__":
    unittest.main()
