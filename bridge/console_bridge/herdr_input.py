"""herdr INPUT client (C1). The only code in the bridge that can type into a pane.

Kept apart from B2's read-only ``HerdrClient`` (which still refuses every write method). This
client can call exactly three herdr methods, each with an explicit pane id:

  * ``pane.send_text``  {pane_id, text}
  * ``pane.send_keys``  {pane_id, keys}      keys from KEY_ALLOW_LIST only
  * ``agent.prompt``    {target: pane_id, text}   (herdr refuses it when the agent is blocked)

Nothing else: no ``server.stop``, ``server.reload_config``, plugin or integration install,
``pane.edit_scrollback``, takeover/control, close, kill, ``pane.send_input`` (``pane run``), and
no general "call this method" entry point.

Only ``control.py`` constructs it: the constructor needs ``CONSTRUCT_KEY``, which only
``control.py`` imports (a test checks that no other module mentions this class). The pane id
is always required, because herdr would otherwise use the *focused* pane.

Standard library only.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import socket
import threading
import time
from typing import Any, Dict, List

from .herdr_client import (HerdrConnectionError, HerdrError, HerdrTimeout, _LineSocket,
                           _loads)

# The only methods this client will ever send.
INPUT_METHODS = frozenset({"pane.send_text", "pane.send_keys", "agent.prompt"})

# Key names the bridge may send (herdr key-combo strings). Digits are for approval options.
KEY_ALLOW_LIST = frozenset({
    "esc", "ctrl+c", "tab", "shift+tab", "up", "down", "left", "right", "enter",
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9",
})
MAX_KEYS = 8
MAX_TEXT = 4000            # characters
_PANE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
# Control characters are refused in text: a C0/C1 byte (Esc, Ctrl+C, ...) inside "text" would
# act as a key and dodge the key tier. Newline and tab are the only ones allowed.
_BAD_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

CONSTRUCT_KEY = object()   # only control.py passes this


class InputRefused(ValueError):
    """The input was refused locally, before anything was sent."""


def check_text(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise InputRefused("text must be a non-empty string")
    if len(text) > MAX_TEXT:
        raise InputRefused("text longer than %d characters" % MAX_TEXT)
    if _BAD_CHARS.search(text):
        raise InputRefused("text holds control characters")
    return text


def check_keys(keys: Any) -> List[str]:
    if not isinstance(keys, list) or not keys or len(keys) > MAX_KEYS:
        raise InputRefused("keys must be a list of 1 to %d key names" % MAX_KEYS)
    for k in keys:
        if not isinstance(k, str) or k not in KEY_ALLOW_LIST:
            raise InputRefused("key not allowed")
    return list(keys)


def check_pane_id(pane_id: Any) -> str:
    if not isinstance(pane_id, str) or not _PANE_ID.match(pane_id):
        raise InputRefused("a valid pane id is required")
    return pane_id


class HerdrInputClient:
    """Sends input to one herdr server. One short connection per call."""

    def __init__(self, socket_path: str, *, key: object = None, timeout: float = 5.0):
        if key is not CONSTRUCT_KEY:
            raise PermissionError("HerdrInputClient is constructed only by control.py")
        self.socket_path = os.path.expanduser(socket_path)
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._id_lock = threading.Lock()

    # -- the three input methods ------------------------------------------
    def send_text(self, pane_id: str, text: str) -> Dict[str, Any]:
        return self._call("pane.send_text", {"pane_id": check_pane_id(pane_id),
                                             "text": check_text(text)})

    def send_keys(self, pane_id: str, keys: List[str]) -> Dict[str, Any]:
        return self._call("pane.send_keys", {"pane_id": check_pane_id(pane_id),
                                             "keys": check_keys(keys)})

    def agent_prompt(self, pane_id: str, text: str) -> Dict[str, Any]:
        return self._call("agent.prompt", {"target": check_pane_id(pane_id),
                                           "text": check_text(text)})

    # -- plumbing (private) -------------------------------------------------
    def _next_id(self) -> str:
        with self._id_lock:
            return "c1-%d" % next(self._ids)

    def _call(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method not in INPUT_METHODS:
            raise InputRefused("method not allowed by the input client: %s" % method)
        req_id = self._next_id()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except socket.timeout:
            sock.close()
            raise HerdrTimeout("connect timed out")
        except OSError as exc:
            sock.close()
            raise HerdrConnectionError("cannot connect to herdr: %s" % exc)
        ls = _LineSocket(sock)
        try:
            payload = json.dumps({"id": req_id, "method": method, "params": params},
                                 separators=(",", ":"))
            try:
                sock.sendall(payload.encode("utf-8") + b"\n")
            except OSError as exc:
                raise HerdrConnectionError("write failed: %s" % exc)
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                line = ls.read_line(remaining) if remaining > 0 else None
                if line is None:
                    raise HerdrTimeout("no response to %s within %.1fs" % (method, self.timeout))
                msg = _loads(line)
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    err = msg["error"] or {}
                    raise HerdrError(str(err.get("code", "error")), str(err.get("message", "")))
                result = msg.get("result")
                return result if isinstance(result, dict) else {}
        finally:
            ls.close()
