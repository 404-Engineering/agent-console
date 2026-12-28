"""Answering a waiting item, bridge half (C4; plan section 3 WaitingItem, section 8 Tier 1, 14.3).

`WaitingAnswerer.answer(caller, item_id, body)` is a Tier 1 action:

  * **The id** is checked strictly (`[A-Za-z0-9][A-Za-z0-9._-]*`, at most 128, no `..`) and is
    only ever matched against names that `os.listdir` returned for the waiting folder: first a
    file whose front matter `id:` equals it (the id the API shows), else a file named `<id>.md`.
    Symlinks and anything that is not a regular file are refused; the resolved path must stay
    in the (resolved) folder; the file is opened with O_NOFOLLOW.
  * **The answer** is one line, at most 1000 characters, no control characters, and nothing the
    waiting reader would cut as a comment (`#` at the start or after a space). If the item has
    `options`, the answer must be one of them (exact, else a unique case-insensitive match,
    stored as the option's own spelling) unless the item says `free_text: true` (default false).
    Secret-looking answers are refused (shared filter).
  * **Compare-and-set:** the item's status must still be `expected_status` (only `open` is
    accepted), re-read under a lock; and the file's bytes are compared again right before the
    atomic replace, so a concurrent edit or answer makes this one fail rather than overwrite.
  * **The write** changes only the `status`, `answer`, `answered_at` (ISO, local time) and
    `answered_by` (the device name) lines of the front matter (inline `# comments` kept; missing
    keys are added before the closing `---`). Every other byte, body included, is unchanged. The
    result is re-parsed and checked before it replaces the file (temp file in the same folder,
    same mode, fsync, `os.replace`).
  * **Audit first:** a `received` line, then `refused` or `answering` BEFORE the write (if that
    line cannot be written nothing is written: 503), then `answered` or `failed` after it.
  * **Tell the session** (optional): a fixed-shape prompt `Owner answered <id>: <answer>`,
    only to an agent pane on this server, outside any sensitive workspace, through C1's
    `Controller.request(caller, TEXT, ...)` (compare-and-send, rate limits, its own audit lines).
    Shell panes and sensitive workspaces are refused here (they need Tier 3 / 3T). The pane's
    department must equal the item's `from` department (SR1 F7: the waiting file is agent-written,
    so it must not steer the owner's answer into another department's composer); C1 checks it again
    on its own fresh read (`department=`). If the prompt is not sent, the answer stays saved and
    the response says why (`other_department`, ...).
  * **Clocks** (SR1 F10): the rate limit uses the monotonic clock; the wall clock only gives
    `answered_at`.

Standard library only. Never raises for a bad request: every entry point returns (status, body).
"""
from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from . import control
from .readers import waiting as waiting_reader
from .secret_filter import looks_secret

ACTION = "waiting_answer"
TELL_ACTION = "waiting_tell"
ANSWER_MAX = 1000
ITEM_MAX_BYTES = 256 * 1024
ANSWERS_PER_MIN = 30
ID_MAX = 128

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TERMINAL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SERVER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")
_COMMENT_LIKE = re.compile(r"(?:^|\s)#")
_TRUE = ("true", "yes", "on", "1")

ANSWER_KEYS = ("status", "answer", "answered_at", "answered_by")


class Refused(Exception):
    def __init__(self, status, code, message, extra=None, audit=True):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message
        self.extra = extra or {}
        self.audit = audit


class AuditDown(Exception):
    """The audit line could not be written: write nothing."""


# ---------------------------------------------------------------- parser shim (B4's reader + free_text)
def parse_bool(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TRUE


def load_item(text, path=None):
    """(WaitingItem, free_text). B4's strict parser, plus the `free_text: true` key (default false)."""
    item = waiting_reader.parse_item(text, path)
    return item, parse_bool(item.extra.get("free_text"))


# ---------------------------------------------------------------- id and file lookup
def valid_id(item_id) -> bool:
    return isinstance(item_id, str) and bool(_ID_RE.match(item_id)) and ".." not in item_id


def _read_regular(path, limit=ITEM_MAX_BYTES):
    """Bytes of a regular file opened without following a symlink; None if it isn't one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, None
        if st.st_size > limit:
            raise Refused(409, "too_large", "the waiting file is too large to edit here")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
            total += len(b)
            if total > limit:
                raise Refused(409, "too_large", "the waiting file is too large to edit here")
        return b"".join(chunks), st
    finally:
        os.close(fd)


def find_item_file(folder, item_id) -> str:
    """The path of the waiting file for `item_id`. Raises Refused (404/409) otherwise.

    The path is built only from a name `os.listdir` returned, never from the request.
    """
    if not valid_id(item_id):
        raise Refused(400, "bad_id", "the item id is not valid")
    real_folder = os.path.realpath(folder)
    try:
        names = os.listdir(real_folder)
    except FileNotFoundError:
        raise Refused(404, "not_found", "no such waiting item") from None
    except OSError:
        raise Refused(503, "folder_unreadable", "the waiting folder cannot be read") from None
    md = sorted(n for n in names if n.endswith(".md") and not n.startswith("."))
    hits = []
    for name in md:
        path = os.path.join(real_folder, name)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
        except OSError:
            continue
        try:
            data, _ = _read_regular(path)
            if data is None:
                continue
            item = waiting_reader.parse_item(data.decode("utf-8"), path)
        except (Refused, UnicodeDecodeError, waiting_reader.WaitingParseError):
            continue
        if item.id == item_id:
            hits.append(name)
    if len(hits) > 1:
        raise Refused(409, "duplicate_id", "more than one waiting file has this id")
    if hits:
        name = hits[0]
    elif item_id + ".md" in names:
        name = item_id + ".md"
    else:
        raise Refused(404, "not_found", "no such waiting item")
    path = os.path.join(real_folder, name)
    try:
        st = os.lstat(path)
    except OSError:
        raise Refused(404, "not_found", "no such waiting item") from None
    if stat.S_ISLNK(st.st_mode):
        raise Refused(409, "symlink", "the waiting file is a symlink; it is not edited through the app")
    if not stat.S_ISREG(st.st_mode):
        raise Refused(409, "not_regular_file", "the waiting entry is not a regular file")
    if os.path.dirname(os.path.realpath(path)) != real_folder:
        raise Refused(409, "outside_folder", "the waiting file resolves outside the folder")
    return path


# ---------------------------------------------------------------- front matter edit
def encode_value(value: str) -> str:
    """A front-matter value the waiting reader reads back unchanged (callers check `#` first)."""
    if not value:
        return ""
    if value[0] in "[\"'":
        return '"%s"' % value          # the reader strips one pair of matching quotes
    return value


def update_front_matter(text: str, updates: Dict[str, str]) -> str:
    """Set `key: value` for each update; keep every other character of `text` as it was.

    An existing line keeps its inline comment and its line ending; a missing key is added just
    before the closing `---`, with the file's own newline.
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        raise waiting_reader.WaitingParseError("file must start with '---'")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise waiting_reader.WaitingParseError("front matter is not closed with '---'") from None
    first = lines[0]
    newline = first[len(first.rstrip("\r\n")):] or "\n"
    done = set()
    for i in range(1, end):
        line = lines[i]
        for key, value in updates.items():
            if line.startswith(key + ":") and key not in done:
                content = line.rstrip("\r\n")
                ending = line[len(content):]
                rest = content[len(key) + 1:]
                m = re.search(r"\s+#", rest)
                comment = rest[m.start():] if m else ""
                enc = encode_value(value)
                lines[i] = ("%s: %s" % (key, enc) if enc else "%s:" % key) + comment + ending
                done.add(key)
                break
    extra = []
    for key, value in updates.items():
        if key not in done:
            enc = encode_value(value)
            extra.append(("%s: %s" % (key, enc) if enc else "%s:" % key) + newline)
    lines[end:end] = extra
    return "".join(lines)


def _body_bytes(text: str) -> str:
    """Everything after the closing `---` line, exactly."""
    lines = text.splitlines(keepends=True)
    end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    return "".join(lines[end + 1:])


def check_answer_text(answer) -> str:
    """The stripped answer, or raise Refused(400/422)."""
    if not isinstance(answer, str) or not answer.strip():
        raise Refused(400, "bad_request", "answer must be a non-empty string", {"field": "answer"})
    a = answer.strip()
    if len(a) > ANSWER_MAX:
        raise Refused(400, "bad_answer", "the answer is longer than %d characters" % ANSWER_MAX,
                      {"field": "answer"})
    if _CONTROL_CHARS.search(a):
        raise Refused(400, "bad_answer", "the answer must be one line with no control characters",
                      {"field": "answer"})
    if _COMMENT_LIKE.search(a):
        raise Refused(400, "bad_answer",
                      "the answer may not hold '#' at the start or after a space (it would be "
                      "read as a comment)", {"field": "answer"})
    return a


def _clean_device(name, fallback):
    s = _CONTROL_CHARS.sub(" ", str(name or "")).replace("#", "").strip()[:80]
    return s or fallback


# ---------------------------------------------------------------- the answerer
class WaitingAnswerer:
    def __init__(self, folder: str, audit, server_id: str, controller=None,
                 clock: Callable[[], float] = time.time, tz=None,
                 on_change: Optional[Callable[[], None]] = None,
                 monotonic: Optional[Callable[[], float]] = None):
        """`clock`: wall clock, for `answered_at` only. `monotonic`: the rate-limit clock. Left
        None, it is `time.monotonic` when `clock` is the real wall clock, else `clock` itself
        (a test's fake clock drives both)."""
        self.folder = folder
        self.audit = audit
        self.server_id = server_id
        self.controller = controller          # C1's control.Controller, or None (no tell)
        self.clock = clock
        self.mono = monotonic or (time.monotonic if clock is time.time else clock)
        if isinstance(tz, str):               # e.g. the runtime's "America/New_York"
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(tz)
            except Exception:
                tz = None
        self.tz = tz                          # None: the machine's local zone
        self.on_change = on_change
        self._lock = threading.Lock()
        self._limit = control.RateLimiter(ANSWERS_PER_MIN)

    # ------------------------------------------------------------ audit
    def _base(self, caller, item_id):
        return {"event": "waiting", "action": ACTION, "server": self.server_id,
                "device": caller.device_name, "node": caller.node, "user": caller.user,
                "item": item_id[:ID_MAX] if isinstance(item_id, str) else None,
                "department_id": None}

    def _write(self, rec):
        try:
            self.audit.append(rec)
        except Exception as e:                  # any failure: write nothing
            sys.stderr.write("console-bridge: waiting audit write failed: %s\n" % type(e).__name__)
            raise AuditDown()

    def _after(self, rec):
        try:
            self.audit.append(rec)
        except Exception:
            sys.stderr.write("console-bridge: waiting audit (after write) failed\n")

    def _local_now(self) -> str:
        t = self.clock()
        dt = datetime.fromtimestamp(t, self.tz) if self.tz is not None else \
            datetime.fromtimestamp(t).astimezone()
        return dt.isoformat(timespec="seconds")

    # ------------------------------------------------------------ entry point
    def answer(self, caller, item_id, body) -> Tuple[int, Dict[str, Any]]:
        base = self._base(caller, item_id)
        raw = body.get("answer") if isinstance(body, dict) else None
        try:
            self._write(dict(base, result="received",
                             answer=control.cut_text(raw) if isinstance(raw, str) else None))
            try:
                return self._answer(caller, item_id, body, base)
            except Refused as r:
                if r.audit:
                    self._write(dict(base, result="refused", code=r.code,
                                     answer=control.cut_text(raw) if isinstance(raw, str) else None))
                return r.status, dict({"error": "refused", "code": r.code, "message": r.message},
                                      **r.extra)
        except AuditDown:
            return 503, {"error": "unavailable"}

    def _answer(self, caller, item_id, body, base):
        if not valid_id(item_id):
            raise Refused(400, "bad_id", "the item id is not valid", {"field": "id"})
        if not isinstance(body, dict):
            raise Refused(400, "bad_request", "body must be a JSON object", {"field": "body"})
        expected = body.get("expected_status", "open")
        if expected != "open":
            raise Refused(400, "bad_request", "expected_status must be \"open\"",
                          {"field": "expected_status"})
        tell = body.get("tell_session", False)
        if not isinstance(tell, bool):
            raise Refused(400, "bad_request", "tell_session must be true or false",
                          {"field": "tell_session"})
        raw = body.get("answer")
        if isinstance(raw, str) and looks_secret(raw):
            raise Refused(422, "secret_text",
                          "the answer looks like a secret (key, token); it is never written from the app")
        answer = check_answer_text(raw)
        dev = caller.device_name or caller.node
        mono = self.mono()
        if not self._limit.allow(dev, mono):
            raise Refused(429, "rate_limited", "at most %d answers a minute" % ANSWERS_PER_MIN,
                          {"retry_after": self._limit.retry_after(dev, mono)})

        with self._lock:
            path = find_item_file(self.folder, item_id)
            name = os.path.basename(path)
            base = dict(base, file=name)
            data, st = _read_regular(path)
            if data is None:
                raise Refused(409, "not_regular_file", "the waiting entry is not a regular file")
            try:
                text = data.decode("utf-8")
                item, free_text = load_item(text, path)
            except (UnicodeDecodeError, waiting_reader.WaitingParseError) as e:
                raise Refused(409, "malformed", "the waiting file cannot be read: %s" % str(e)[:120])
            base = dict(base, department_id=item.from_dept)
            if item.status != expected:
                raise Refused(409, "not_open", "the item is no longer open (%s)" % item.status,
                              {"status": item.status})
            if item.options:
                if answer in item.options:
                    pass
                else:
                    folded = [o for o in item.options if o.casefold() == answer.casefold()]
                    if len(folded) == 1:
                        answer = folded[0]
                    elif not free_text:
                        raise Refused(422, "not_an_option", "the answer must be one of the options",
                                      {"options": list(item.options)})
            answered_at = self._local_now()
            answered_by = _clean_device(caller.device_name, caller.node or "device")
            updates = {"status": "answered", "answer": answer, "answered_at": answered_at,
                       "answered_by": answered_by}
            try:
                new_text = update_front_matter(text, updates)
                new_item, _ = load_item(new_text, path)
            except waiting_reader.WaitingParseError as e:
                raise Refused(409, "malformed", "the answer could not be written cleanly: %s" % str(e)[:120])
            self._verify(item, new_item, text, new_text, updates)

            # audit BEFORE the write; if it fails, nothing is written
            self._write(dict(base, result="answering", answer=control.cut_text(answer),
                             answered_at=answered_at, tell_session=tell, session=item.session,
                             from_dept=item.from_dept, kind=item.kind))
            try:
                self._replace(path, data, new_text.encode("utf-8"), st)
            except Refused as r:
                self._after(dict(base, result="refused", code=r.code))
                raise Refused(r.status, r.code, r.message, r.extra, audit=False) from None
            except OSError as e:
                self._after(dict(base, result="failed", code=type(e).__name__))
                raise Refused(500, "write_failed", "the answer could not be written", audit=False) from None
            self._after(dict(base, result="answered", answer=control.cut_text(answer),
                             answered_at=answered_at))
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                pass

        resp = {"answered": True, "item": _item_json(new_item, free_text), "tell": None}
        if tell:
            resp["tell"] = self._tell(caller, new_item, answer)
        return 200, resp

    @staticmethod
    def _verify(old, new, old_text, new_text, updates):
        ok = (new.status == "answered" and new.answer == updates["answer"]
              and new.answered_at == updates["answered_at"] and new.answered_by == updates["answered_by"]
              and new.id == old.id and new.kind == old.kind and new.from_dept == old.from_dept
              and new.session == old.session and new.created == old.created
              and new.options == old.options and new.extra == old.extra and new.body == old.body
              and _body_bytes(new_text) == _body_bytes(old_text))
        if not ok:
            raise Refused(409, "malformed", "the answer could not be written cleanly")

    def _replace(self, path, original: bytes, new: bytes, st):
        folder = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(prefix=".waiting-", suffix=".tmp", dir=folder)
        try:
            try:
                os.fchmod(fd, stat.S_IMODE(st.st_mode))
                view = memoryview(new)
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
                os.fsync(fd)
            finally:
                os.close(fd)
            # compare-and-set on the bytes: someone else may have edited or answered it
            now_bytes, st2 = _read_regular(path)
            if now_bytes != original or st2 is None or st2.st_ino != st.st_ino:
                raise Refused(409, "changed", "the item changed while it was being answered; look again")
            os.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        try:
            dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    # ------------------------------------------------------------ tell the session
    def _tell(self, caller, item, answer) -> Dict[str, Any]:
        out = {"requested": True, "sent": False, "code": None, "message": None,
               "terminal_id": None, "session": item.session}

        def no(code, message):
            out.update(code=code, message=message)
            self._after({"event": "waiting", "action": TELL_ACTION, "server": self.server_id,
                         "device": caller.device_name, "node": caller.node, "user": caller.user,
                         "item": item.id, "session": item.session, "department_id": item.from_dept,
                         "terminal_id": out["terminal_id"], "result": "not_sent", "code": code})
            return out

        if not item.session:
            return no("no_session", "the item names no session; the answer is saved")
        ctl = self.controller
        if ctl is None:
            return no("control_unavailable", "sending to sessions is not available; the answer is saved")
        server, sep, tid = item.session.partition("/")
        if not sep:
            server, tid = None, item.session
        if server is not None and (not _SERVER_RE.match(server) or server != ctl.server_id):
            return no("other_server", "the session is on another server; the answer is saved")
        if not _TERMINAL_RE.match(tid):
            return no("bad_session", "the item's session is not a terminal id; the answer is saved")
        out["terminal_id"] = tid
        try:
            snap = ctl.reader.snapshot()
        except Exception as e:
            return no("herdr_unavailable", "herdr could not be read (%s); the answer is saved"
                      % type(e).__name__)
        view = control.view_from_snapshot(snap, tid)
        if view is None:
            return no("unknown_pane", "the session's pane is not on this server; the answer is saved")
        depts = ctl.departments()
        place = control.decide_tier(control.KEYS, view, depts)   # placement only: never refuses busy
        if place.allowed and place.sensitive:
            return no("sensitive_pane", "sensitive sessions need the Tier 3T confirmation; "
                      "send it from the session's composer. The answer is saved")
        if not place.allowed or place.department_id is None:
            return no(place.code or "unmapped_pane", "%s; the answer is saved"
                      % (place.message or "the session's pane is in no department"))
        if not item.from_dept or place.department_id != item.from_dept:
            return no("other_department", "the session is not in the item's department (%s); "
                      "the prompt was not sent. The answer is saved" % (item.from_dept or "none"))
        if not view.agent:
            return no("shell_pane", "the session is a plain shell pane (Tier 3); "
                      "send it from the terminal. The answer is saved")
        decision = control.decide_tier(control.TEXT, view, depts)
        if not decision.allowed:
            return no(decision.code or "refused", "%s; the answer is saved" % (decision.message or "refused"))
        if decision.tier != control.T1:
            return no("not_tier1", "this session needs a confirmation; the answer is saved")
        prompt = "Owner answered %s: %s" % (item.id, answer)
        # tier1_only: if the pane changed since the check above, C1 refuses (`not_tier1`) instead
        # of opening a pending action. Nothing is sent and nothing is left to confirm.
        status, resp = ctl.request(caller, control.TEXT, {"terminal_id": tid, "text": prompt},
                                   tier1_only=True, department=item.from_dept)
        if status == 200 and resp.get("sent"):
            out.update(sent=True, code=None, message="sent", tier=resp.get("tier"))
            return out
        if status == 409 and resp.get("code") == "other_department":
            out.update(code="other_department",
                       message="the session moved out of the item's department; the prompt was "
                               "not sent. The answer is saved")
            return out
        if status == 409 and resp.get("code") == "not_tier1":
            # The pane changed between our check and C1's read: nothing was sent, no pending.
            out.update(code="needs_confirmation",
                       message="the session now needs a confirmation; nothing was sent. The answer is saved")
            return out
        out.update(code=resp.get("code") or "unavailable",
                   message="%s; the answer is saved" % (resp.get("message") or "not sent"))
        return out


def _item_json(item, free_text):
    return {"id": item.id, "status": item.status, "kind": item.kind, "from": item.from_dept,
            "session": item.session, "created": item.created.timestamp(),
            "options": list(item.options) if item.options else None, "free_text": free_text,
            "answer": item.answer, "answered_at": item.answered_at, "answered_by": item.answered_by}
