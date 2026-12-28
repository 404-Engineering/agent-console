"""Peer-down check (plan section 6, "push rules").

Each bridge polls the other server's ``GET /health`` and raises ``server_down`` (urgent) once the
peer has been unreachable for 5 minutes. Once the Linux server runs Coordinator, a sleeping Mac is normal: it
shows as "asleep" and is NOT pushed, unless a Mac job is due or Mac work has been queued for more
than 12 hours.

Pure parts take time and inputs as arguments. The one real network call, ``http_health_check``,
uses ``urllib`` with a short timeout and an injectable ``urlopen``; nothing in the tests or the
live checks calls it against a real peer. Standard library only.

Config (data handled here, not in config.py)::

    {"peer_health_urls": {"mac": "http://100.100.100.2:8765/health"},
     "mac_sleep_is_normal": false}

URLs must point at the vpn (100.64.0.0/10, or a ``*.ts.net`` name) or at localhost, so a
typo can never send a request off the vpn.
"""

from __future__ import annotations

import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

DOWN_AFTER_S = 5 * 60            # unreachable this long -> server_down
MAC_QUEUE_PUSH_S = 12 * 3600     # Mac work queued this long while it sleeps -> push
HEALTH_TIMEOUT_S = 3.0

UP = "up"
DOWN = "down"
ASLEEP = "asleep"
UNREACHABLE = "unreachable"      # down, but not for long enough to alert yet
UNKNOWN = "unknown"              # never polled

_VPN_V4 = ipaddress.ip_network("100.64.0.0/10")


class PeerConfigError(ValueError):
    pass


@dataclass(frozen=True)
class PeerConfig:
    health_urls: Dict[str, str]          # peer server id -> URL
    mac_sleep_is_normal: bool = False


def _check_url(peer: str, url) -> str:
    if not isinstance(url, str):
        raise PeerConfigError("peer_health_urls[%r] must be a string" % peer)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PeerConfigError("peer_health_urls[%r] must be an http(s) URL" % peer)
    host = parts.hostname
    ok = False
    try:
        ip = ipaddress.ip_address(host)
        ok = ip in _VPN_V4 or ip.is_loopback
    except ValueError:
        ok = host == "localhost" or host.endswith(".ts.net")
    if not ok:
        raise PeerConfigError("peer_health_urls[%r]: host must be on the vpn or localhost" % peer)
    return url


def parse_peer_config(data: dict) -> PeerConfig:
    """Read ``peer_health_urls`` and ``mac_sleep_is_normal`` from a decoded config object.
    Both are optional (no URLs = no peer check)."""
    if not isinstance(data, dict):
        raise PeerConfigError("config must be an object")
    urls = data.get("peer_health_urls", {})
    if not isinstance(urls, dict):
        raise PeerConfigError("peer_health_urls must be an object of server id to URL")
    out = {str(k): _check_url(str(k), v) for k, v in urls.items()}
    flag = data.get("mac_sleep_is_normal", False)
    if not isinstance(flag, bool):
        raise PeerConfigError("mac_sleep_is_normal must be true or false")
    return PeerConfig(out, flag)


# ------------------------------------------------------------------ the one real call
def http_health_check(url: str, timeout: float = HEALTH_TIMEOUT_S, urlopen: Optional[Callable] = None) -> bool:
    """GET ``url``; True for a 2xx answer, False for anything else (refused, timeout, 4xx/5xx).
    Never raises. ``urlopen`` is injectable; tests never reach a real network."""
    opener = urlopen or urllib.request.urlopen
    try:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "agent-console-peer-check"})
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            return 200 <= int(status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False
    except Exception:       # a broken fake or odd response must not stop the watcher
        return False


# ------------------------------------------------------------------ state over time
@dataclass(frozen=True)
class PeerCondition:
    """What the watcher needs: one per peer. ``alert`` True means server_down should be open."""
    peer: str
    status: str                      # up | unreachable | down | asleep | unknown
    alert: bool
    down_since: Optional[float] = None
    text: str = ""


class PeerMonitor:
    """Remembers when each peer first stopped answering. ``poll`` does the checks."""

    def __init__(self, urls: Dict[str, str], check: Optional[Callable[[str], bool]] = None,
                 mac_sleep_is_normal: bool = False, mac_id: str = "mac"):
        self.urls = dict(urls)
        self._check = check or http_health_check
        self.mac_sleep_is_normal = mac_sleep_is_normal
        self.mac_id = mac_id
        self._down_since: Dict[str, Optional[float]] = {}
        self._last_ok: Dict[str, float] = {}
        self._polled: set = set()

    @classmethod
    def from_config(cls, cfg: PeerConfig, check: Optional[Callable[[str], bool]] = None) -> "PeerMonitor":
        return cls(cfg.health_urls, check, cfg.mac_sleep_is_normal)

    def poll(self, now: float) -> None:
        """Check every peer once. Call from the watcher's thread (the check may block up to its timeout)."""
        for peer, url in self.urls.items():
            ok = bool(self._check(url))
            self.record(peer, ok, now)

    def record(self, peer: str, reachable: bool, now: float) -> None:
        """Feed one result (used by poll, and directly by tests)."""
        self._polled.add(peer)
        if reachable:
            self._down_since[peer] = None
            self._last_ok[peer] = now
        elif self._down_since.get(peer) is None:
            self._down_since[peer] = now

    def conditions(self, now: float, mac_job_due: bool = False,
                   mac_queued_since: Optional[float] = None) -> List[PeerCondition]:
        return [peer_condition(p, self._down_since.get(p), p in self._polled, now,
                               self.mac_sleep_is_normal and p == self.mac_id,
                               mac_job_due, mac_queued_since) for p in sorted(self.urls)]


def peer_condition(peer: str, down_since: Optional[float], polled: bool, now: float,
                   sleep_is_normal: bool = False, mac_job_due: bool = False,
                   mac_queued_since: Optional[float] = None) -> PeerCondition:
    """The decision, with every input passed in.

    * never polled                        -> unknown (no alert, and the watcher keeps an open one)
    * answering                           -> up
    * unreachable for under 5 minutes     -> unreachable (no alert yet)
    * 5 minutes or more                   -> down: ``server_down`` (urgent), EXCEPT
    * a Mac that is allowed to sleep      -> asleep (no push), unless ``mac_job_due`` or its work
      has been queued (``mac_queued_since``) for more than 12 hours: then down.
    """
    if not polled:
        return PeerCondition(peer, UNKNOWN, False)
    if down_since is None:
        return PeerCondition(peer, UP, False)
    gone_for = now - down_since
    if gone_for < DOWN_AFTER_S:
        return PeerCondition(peer, UNREACHABLE, False, down_since)
    mins = int(gone_for // 60)
    if sleep_is_normal:
        queued_long = mac_queued_since is not None and now - mac_queued_since > MAC_QUEUE_PUSH_S
        if not mac_job_due and not queued_long:
            return PeerCondition(peer, ASLEEP, False, down_since, "%s asleep" % peer)
        why = "a job is due" if mac_job_due else "work queued over 12 hours"
        return PeerCondition(peer, DOWN, True, down_since,
                             "%s is asleep or unreachable (%d min) and %s" % (peer, mins, why))
    return PeerCondition(peer, DOWN, True, down_since, "%s bridge unreachable for %d min" % (peer, mins))


def any_job_due(jobs: Iterable, now, window_s: float = 15 * 60) -> bool:
    """Helper for ``mac_job_due``: true if any scheduled job (readers.jobs.Job) has an expected
    fire within ``window_s`` before or after ``now`` (an aware datetime)."""
    from datetime import timedelta
    w = timedelta(seconds=window_s)
    for job in jobs:
        sched = getattr(job, "schedule", None)
        if sched is None:
            continue
        prev = sched.previous_fire(now)
        nxt = sched.next_after(now)
        if (prev is not None and now - prev <= w) or (nxt is not None and nxt - now <= w):
            return True
    return False
