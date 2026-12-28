"""Read-only query and export over the audit log (A1, plan sections 3 and 8).

Reads `<audit_dir>/YYYY-MM.jsonl` (written by audit.py). Never writes, except that the route
layer (routes_audit.py) logs an `audit_export` line through the normal AuditLog.

Order and paging: newest first means *latest position in the newest month file first* (the
files are append-only, so file position is arrival order). A cursor is `YYYY-MM:<byte offset>`
of the last line returned; the next page continues strictly before that offset, then in older
months. Lines appended after the first page sit after the cursor, so they never shift a page.

Every text field that leaves this module is cut by the shared secret filter again.
"""
import csv
import datetime
import io
import json
import os
import re
from typing import Any, Dict, List, Optional

from . import prompt_parse

DEFAULT_PAGE = 100
MAX_PAGE = 500
EXPORT_MAX_ROWS = 10_000

_MONTH_FILE = re.compile(r"^(\d{4})-(\d{2})\.jsonl$")
_CURSOR = re.compile(r"^(\d{4}-\d{2}):(\d{1,15})$")

# filter name -> record keys that may hold it (first non-missing wins)
FILTER_KEYS = {
    "device": ("device",),
    "server": ("server", "server_id"),
    "department": ("department_id", "department"),
    "session": ("terminal_id",),
    "action": ("action",),
    "tier": ("tier",),
    "result": ("result",),
}

CSV_COLUMNS = ["ts", "event", "device", "server", "department", "terminal_id", "action", "tier",
               "result", "code", "text", "keys", "option", "prompt_text", "pending_id",
               "method", "path", "status", "reason"]


class QueryError(ValueError):
    """A bad filter value. `.field` names it."""

    def __init__(self, field):
        super().__init__(field)
        self.field = field


# ------------------------------------------------------------------ secret cut
# Known id/hash fields keep their value when it has exactly the shape the bridge writes: a hex
# digest (`hash`, `prompt_hash`, `argv_hash`) or a `secrets.token_urlsafe` id (`pending_id`).
# Anything else in those fields is cut like any other text.
ID_FIELDS = frozenset({"hash", "prompt_hash", "argv_hash", "pending_id"})
_HEX_ID = re.compile(r"^[0-9a-f]{16,128}$")
_TOKEN_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _is_known_id(key, value):
    """An id field whose value has an id's shape and matches no known token prefix (so a
    `glpat-...` that landed in `pending_id` is still cut)."""
    from .secret_filter import looks_secret_by_name
    return key in ID_FIELDS and isinstance(value, str) and bool(
        _HEX_ID.match(value) or _TOKEN_ID.match(value)) and not looks_secret_by_name(value)


def cut(value):
    """Return `value` with every string in it passed through the shared secret filter."""
    if isinstance(value, str):
        masked, _ = prompt_parse.mask_secrets(value)
        return masked
    if isinstance(value, list):
        return [cut(v) for v in value]
    if isinstance(value, dict):
        return {k: (v if _is_known_id(k, v) else cut(v)) for k, v in value.items()}
    return value


# ------------------------------------------------------------------ filters
def parse_time(text, end_of_day=False):
    """`YYYY-MM-DD` or ISO 8601 (`Z` or offset; naive means UTC) -> epoch seconds, or raise.

    A date-only `until` covers that whole day (end_of_day=True).
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty")
    t = text.strip()
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", t))
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(t)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    ts = dt.timestamp()
    if date_only and end_of_day:
        ts += 86400 - 1e-6
    return ts


class Filters:
    def __init__(self, device=None, server=None, department=None, session=None, action=None,
                 tier=None, result=None, since=None, until=None):
        self.match: Dict[str, List[str]] = {}
        for name, val in (("device", device), ("server", server), ("department", department),
                          ("session", session), ("action", action), ("tier", tier),
                          ("result", result)):
            vals = [val] if isinstance(val, str) else list(val or [])
            vals = [v for v in vals if v != ""]
            if any(not isinstance(v, str) or len(v) > 200 for v in vals):
                raise QueryError(name)
            if vals:
                self.match[name] = vals
        self.since_text, self.until_text = since or None, until or None
        try:
            self.since = parse_time(since) if since else None
        except (ValueError, TypeError):
            raise QueryError("since")
        try:
            self.until = parse_time(until, end_of_day=True) if until else None
        except (ValueError, TypeError):
            raise QueryError("until")
        if self.since is not None and self.until is not None and self.since > self.until:
            raise QueryError("until")

    def describe(self):
        """The filter as given (for the audit_export line and responses), secret-cut."""
        d = {k: (v[0] if len(v) == 1 else list(v)) for k, v in self.match.items()}
        if self.since_text:
            d["since"] = self.since_text
        if self.until_text:
            d["until"] = self.until_text
        return cut(d)

    def accepts(self, rec):
        for name, wanted in self.match.items():
            got = None
            for key in FILTER_KEYS[name]:
                if rec.get(key) is not None:
                    got = rec[key]
                    break
            if got is None or str(got) not in wanted:
                return False
        if self.since is not None or self.until is not None:
            ts = _rec_time(rec)
            if ts is None:
                return False
            if self.since is not None and ts < self.since:
                return False
            if self.until is not None and ts > self.until:
                return False
        return True


def _rec_time(rec):
    ts = rec.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        return parse_time(ts)
    except (ValueError, TypeError):
        return None


# ------------------------------------------------------------------ files
def _month_start(y, m):
    return datetime.datetime(y, m, 1, tzinfo=datetime.timezone.utc).timestamp()


def _month_files(audit_dir, filters):
    """[(YYYY-MM, path)] newest first, only the months the date range can touch."""
    try:
        names = os.listdir(audit_dir)
    except OSError:
        return []
    out = []
    for n in names:
        m = _MONTH_FILE.match(n)
        if not m:
            continue
        y, mo = int(m.group(1)), int(m.group(2))
        if not 1 <= mo <= 12:
            continue
        start = _month_start(y, mo)
        end = _month_start(y + (mo == 12), mo % 12 + 1)
        # audit.py stamps `ts` and picks the file from the same UTC instant: no slack needed.
        if filters.since is not None and end <= filters.since:
            continue
        if filters.until is not None and start > filters.until:
            continue
        out.append(("%04d-%02d" % (y, mo), os.path.join(audit_dir, n)))
    out.sort(reverse=True)
    return out


def parse_cursor(cursor):
    if cursor in (None, ""):
        return None
    m = _CURSOR.match(cursor) if isinstance(cursor, str) else None
    if not m:
        raise QueryError("cursor")
    return m.group(1), int(m.group(2))


class Page:
    def __init__(self, rows, next_cursor, malformed, scanned):
        self.rows = rows
        self.next_cursor = next_cursor
        self.malformed = malformed      # unreadable lines met while scanning
        self.scanned = scanned          # lines looked at


def _lines_backwards(path, before):
    """Yield (offset, raw bytes) of complete lines, last first, only offsets < `before`.

    Reads one snapshot of the file; a partial last line (no newline yet) is ignored.
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return
    end = data.rfind(b"\n") + 1          # drop an unfinished last line
    data = data[:end]
    pos = end
    while pos > 0:
        start = data.rfind(b"\n", 0, pos - 1) + 1
        if before is None or start < before:
            yield start, data[start:pos - 1]
        pos = start


def query(audit_dir, filters=None, limit=DEFAULT_PAGE, cursor=None, apply_cut=True):
    """One page of matching rows, newest first. `limit` is clamped to 1..MAX_PAGE."""
    filters = filters or Filters()
    limit = max(1, min(int(limit), MAX_PAGE))
    cur = parse_cursor(cursor)
    rows: List[Dict[str, Any]] = []
    malformed = scanned = 0
    last = None
    more = False
    for month, path in _month_files(audit_dir, filters):
        if cur is not None and month > cur[0]:
            continue
        before = cur[1] if (cur is not None and month == cur[0]) else None
        for offset, raw in _lines_backwards(path, before):
            if not raw.strip():
                continue
            scanned += 1
            try:
                rec = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                malformed += 1
                continue
            if not isinstance(rec, dict):
                malformed += 1
                continue
            if not filters.accepts(rec):
                continue
            if len(rows) >= limit:
                more = True
                break
            rows.append(cut(rec) if apply_cut else rec)
            last = "%s:%d" % (month, offset)
        if more:
            break
    return Page(rows, last if more else None, malformed, scanned)


def export_rows(audit_dir, filters=None, max_rows=EXPORT_MAX_ROWS):
    """All matching rows newest first, up to `max_rows`. Returns (rows, truncated, malformed)."""
    rows, malformed, cursor = [], 0, None
    while True:
        want = min(MAX_PAGE, max_rows - len(rows) + 1)
        page = query(audit_dir, filters, limit=want, cursor=cursor)
        malformed += page.malformed
        rows.extend(page.rows)
        if len(rows) > max_rows:
            return rows[:max_rows], True, malformed
        if page.next_cursor is None:
            return rows, False, malformed
        cursor = page.next_cursor


# ------------------------------------------------------------------ CSV
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n",
                  "\uff1d", "\uff0b", "\uff0d", "\uff20")     # full-width = + - @ too
# Leading characters some spreadsheets skip before looking for a formula sign.
_SKIPPED_LEAD = " \u00a0\u3000\ufeff\u200b"


def neutralise(cell):
    """Make a cell safe to open in a spreadsheet (FX3/F9): a cell whose first character, after
    any leading spaces, is = + - @ (ASCII or full-width), tab, CR or LF gets a leading `'`."""
    if isinstance(cell, str) and cell.lstrip(_SKIPPED_LEAD).startswith(_FORMULA_START):
        return "'" + cell
    return cell


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value)
    elif isinstance(value, dict):
        value = json.dumps(value, separators=(",", ":"), sort_keys=True)
    elif not isinstance(value, str):
        value = str(value)
    return neutralise(value)


def _csv_row(rec):
    get = lambda *keys: next((rec[k] for k in keys if rec.get(k) is not None), None)
    values = {"department": get("department_id", "department"), "server": get("server", "server_id")}
    return [_cell(values[c] if c in values else rec.get(c)) for c in CSV_COLUMNS]


def to_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for rec in rows:
        w.writerow(_csv_row(rec))
    return buf.getvalue()
