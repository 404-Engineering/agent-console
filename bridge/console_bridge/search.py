"""Transcript search (plan section 3 "TranscriptIndex", section 8 "Transcript search", screen 16).

Indexes this server's Claude Code transcripts (`<root>/<project-dir>/<sessionId>.jsonl` and the
sub-agent files `<root>/<project-dir>/<sessionId>/subagents/*.jsonl`) into a SQLite FTS5 database,
`<search_dir>/index.db` (folder 0700, file 0600; default `~/.local/state/agent-console/search/`).

* One row per message: session id, department (from `cwd`, readers.departments matcher), time,
  role, text. **User and assistant text only**: no tool results, tool inputs, thinking blocks,
  file contents, system/meta lines or local command output.
* Incremental: per-file offset, size, mtime, inode and a hash of the file's head. Growth reads only
  the new bytes; truncation or replacement re-indexes the file; a partial last line waits for the
  next update. A missing, corrupt or old-schema database is rebuilt from the transcripts.
* Retention: rows older than `retention_days` (90, decision 14.21) are dropped at every update.
  The transcripts themselves are only ever read.
* Search: user input is reduced to quoted terms (never raw FTS syntax); filters (department,
  session, role, since/until, subagents); newest first; paging. Only a short snippet is returned.
  Secret-looking lines are dropped before they enter the index (index format 2), and every hit
  passes the shared secret filter again when read: a hit that matches is hidden and counted. 30 searches per minute per device. Query counts per device
  per day (never the query text) go to `<search_dir>/query-counts.json`.
* `open_transcript`: the session's user/assistant messages with every secret-looking line replaced
  by `[line hidden]`, after a `transcript_open` audit line has been written. Only sessions with
  activity inside the retention window can be opened (older ones raise NotAvailable, still
  audited); messages older than the window are left out. One page per call (FX3, SR1 F5): at
  most `limit` messages and about TRANSCRIPT_MAX_BYTES read, newest page first, `before` /
  `after` cursors (per-file byte offsets) for the rest; 10 calls a minute per device.

Standard library only. Nothing here reads the clock except through the injected `now`.
"""

from __future__ import annotations

import base64
import collections
import datetime
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import audit as _audit
from .secret_filter import looks_secret as _shared_looks_secret
from .secret_filter import secret_line_flags
from .readers.departments import DepartmentError, load_departments, match_department
from .transcripts import parse_ts

DEFAULT_ROOT = "~/.claude/projects"
DEFAULT_SEARCH_DIR = "~/.local/state/agent-console/search"
DB_NAME = "index.db"
COUNTS_NAME = "query-counts.json"
# Index format version (SQLite user_version). Bump it whenever what goes into the index changes;
# an index of an older format is emptied in place and rebuilt from the transcripts.
#   1: X1, raw user/assistant text.
#   2: X1F, secret-looking lines dropped at index time.
#   3: FX3 rules at index time (plain `token:` values, percent-decoding, bare key ids, a token
#      wrapped across two lines); FX4 bumped it so older indexes are rebuilt under them.
SCHEMA_VERSION = 3

RETENTION_DAYS = 90
RATE_LIMIT = 30           # searches
RATE_WINDOW_S = 60.0      # per this many seconds, per device
COUNTS_KEEP_DAYS = 400

MAX_QUERY_CHARS = 200
MAX_TERMS = 12
MAX_TERM_CHARS = 64
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SCAN = 5000           # matching rows examined per search (newest first)
MAX_TEXT_CHARS = 20000    # longer messages are cut before indexing
SNIPPET_LINES = 3         # lines around the match
SNIPPET_LINE_CHARS = 200
HEAD_HASH_BYTES = 4096
READ_CHUNK_LINES = 2000   # lines per transaction while indexing
HIDDEN_LINE = "[line hidden]"

# Opening a transcript (FX3, SR1 F5): every request reads a bounded amount and pages by cursor.
TRANSCRIPT_RATE_LIMIT = 10            # opens and pages
TRANSCRIPT_RATE_WINDOW_S = 60.0       # per this many seconds, per device
TRANSCRIPT_DEFAULT_MESSAGES = 200     # messages per page
TRANSCRIPT_MAX_MESSAGES = 500
TRANSCRIPT_MAX_BYTES = 8 * 1024 * 1024        # bytes read per request, all files together
TRANSCRIPT_MIN_FILE_BYTES = 256 * 1024        # each file's share is at least this
TRANSCRIPT_MAX_LINE_BYTES = 1024 * 1024       # longer lines are skipped, never held in memory
TRANSCRIPT_SKIP_BYTES = 16 * 1024 * 1024      # extra bytes scanned (not kept) to get past one
TRANSCRIPT_MAX_SUBAGENT_FILES = 32            # most recently changed first
TRANSCRIPT_MAX_CURSOR_CHARS = 8192            # 33 files with long agent ids still fit
_READ_CHUNK = 64 * 1024
_AID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TERM_RE = re.compile(r"\w+", re.UNICODE)
FILTER_KEYS = {"department", "session", "role", "since", "until", "subagents"}
ROLES = ("user", "assistant")

# Wrapper tags whose content is not something Owner or an agent wrote: the harness's reminders,
# local slash-command output, `!` shell input/output, hook output, task notifications.
_DROP_SECTION_TAGS = (
    "system-reminder", "local-command-stdout", "local-command-stderr", "local-command-caveat",
    "bash-input", "bash-stdout", "bash-stderr", "command-name", "command-message", "command-args",
    "command-contents", "task-notification", "user-prompt-submit-hook", "tool-use-result",
)
_DROP_SECTION_RE = re.compile(
    r"<(%s)\b[^>]*>.*?(?:</\1>|\Z)" % "|".join(re.escape(t) for t in _DROP_SECTION_TAGS),
    re.S)
_SKIP_PREFIXES = ("[Request interrupted", "Caveat: The messages below were generated")

def looks_secret(text: str) -> bool:
    """The one shared filter (secret_filter.py) at normal strength. X1's extra transcript
    patterns now live there. Kept as a module-level name so every check here goes through it."""
    return _shared_looks_secret(text)


class SearchError(ValueError):
    """Bad search input (unknown filter, bad session id, bad date)."""


class NotAvailable(KeyError):
    """The session exists but is older than the retention window, so it cannot be opened.
    A KeyError, so callers that map KeyError to "not found" still refuse it."""

    def __init__(self, session_id: str):
        super().__init__(session_id)
        self.session_id = session_id

    def __str__(self) -> str:
        return "transcript not available (older than the retention window)"


class RateLimited(Exception):
    """More than RATE_LIMIT searches in RATE_WINDOW_S for one device."""

    def __init__(self, device: str, retry_after: float):
        super().__init__("search rate limit reached for %s" % device)
        self.device = device
        self.retry_after = retry_after


class TranscriptRateLimited(RateLimited, OSError):
    """More than TRANSCRIPT_RATE_LIMIT transcript opens or pages in the window for one device.
    Also an OSError, so a route that doesn't know it yet answers 503 rather than 500; a route
    that catches RateLimited first answers 429 with `retry_after`."""

    def __str__(self) -> str:
        return "transcript rate limit reached for %s" % self.device


class CursorError(SearchError):
    """A `before` / `after` transcript cursor that is malformed, or both given."""


# ------------------------------------------------------------------ message extraction
def _clean_text(text: str) -> str:
    text = _DROP_SECTION_RE.sub("", text)
    return text.strip()


def extract_message(obj) -> Optional[Tuple[str, str]]:
    """(role, text) for a user or assistant transcript line, or None.

    Keeps only what a person or the model wrote: user prompts (string content or `text` blocks)
    and assistant `text` blocks. Drops tool_result, tool_use, thinking, images, meta lines,
    compact summaries, API error lines and harness wrapper sections.
    """
    if not isinstance(obj, dict):
        return None
    role = obj.get("type")
    if role not in ROLES:
        return None
    if (obj.get("isMeta") or obj.get("isCompactSummary") or obj.get("isApiErrorMessage")
            or obj.get("isVisibleInTranscriptOnly") or obj.get("toolUseResult") is not None):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    if msg.get("role") not in (None, role):
        return None
    content = msg.get("content")
    parts: List[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" \
                    and isinstance(block.get("text"), str):
                parts.append(block["text"])
    else:
        return None
    pieces = []
    for p in parts:
        c = _clean_text(p)
        if c and not c.startswith(_SKIP_PREFIXES):
            pieces.append(c)
    if not pieces:
        return None
    text = "\n".join(pieces)
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
    return role, text


def build_match_query(query: str) -> Tuple[Optional[str], List[str]]:
    """Turn free text into a safe FTS5 MATCH expression: every word becomes a quoted term and
    the terms are ANDed. FTS operators, quotes, parentheses, column filters and `*` in the input
    are only ever word separators. Returns (expression or None, terms)."""
    if not isinstance(query, str):
        return None, []
    terms = []
    for t in _TERM_RE.findall(query[:MAX_QUERY_CHARS]):
        t = t[:MAX_TERM_CHARS]
        if t and t not in terms:
            terms.append(t)
        if len(terms) >= MAX_TERMS:
            break
    if not terms:
        return None, []
    return " ".join('"%s"' % t.replace('"', '""') for t in terms), terms


def make_snippet(text: str, terms: Iterable[str]) -> str:
    """A few lines around the first line that contains a term (case-insensitive)."""
    lines = [l for l in text.split("\n")]
    folded = [t.casefold() for t in terms]
    idx = 0
    for i, line in enumerate(lines):
        lf = line.casefold()
        if any(t in lf for t in folded):
            idx = i
            break
    start = max(0, idx - (SNIPPET_LINES // 2))
    chosen = lines[start:start + SNIPPET_LINES]
    out = []
    for line in chosen:
        line = line.rstrip()
        if len(line) > SNIPPET_LINE_CHARS:
            lf = line.casefold()
            pos = min([lf.find(t) for t in folded if lf.find(t) >= 0] or [0])
            a = max(0, pos - SNIPPET_LINE_CHARS // 3)
            line = ("\u2026" if a else "") + line[a:a + SNIPPET_LINE_CHARS] + \
                ("\u2026" if a + SNIPPET_LINE_CHARS < len(line) else "")
        out.append(line)
    return "\n".join(out).strip()


def hide_secret_lines(text: str) -> str:
    """Each secret-looking line becomes HIDDEN_LINE; lines are also tested joined with the next
    one, so a token wrapped across two lines is caught (secret_filter.secret_line_flags)."""
    lines = text.split("\n")
    flags = secret_line_flags(lines, looks_secret)
    return "\n".join(HIDDEN_LINE if f else l for l, f in zip(lines, flags))


def drop_secret_lines(text: str) -> Tuple[str, int]:
    """Index-time filter: (text without its secret-looking lines, number of lines dropped).
    Wrapped tokens are caught as in hide_secret_lines."""
    lines = text.split("\n")
    flags = secret_line_flags(lines, looks_secret)
    kept = [l for l, f in zip(lines, flags) if not f]
    return "\n".join(kept).strip(), sum(flags)


# ------------------------------------------------------------------ small helpers
def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o700)


def _ensure_private_file(path: str) -> None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _to_epoch(value, end_of_day=False) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise SearchError("dates must be epoch seconds or ISO strings")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            try:
                d = datetime.datetime.strptime(value, "%Y-%m-%d").replace(
                    tzinfo=datetime.timezone.utc)
            except ValueError:
                raise SearchError("bad date %r" % value)
            return d.timestamp() + (86400.0 if end_of_day else 0.0)
        ts = parse_ts(value)
        if ts is None:
            raise SearchError("bad date %r" % value)
        return ts
    raise SearchError("dates must be epoch seconds or ISO strings")


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class RateLimiter:
    """Sliding window per key; `now` is injectable."""

    def __init__(self, limit=RATE_LIMIT, window=RATE_WINDOW_S, now: Callable[[], float] = time.time):
        self.limit = limit
        self.window = window
        self._now = now
        self._hits: Dict[str, collections.deque] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> Optional[float]:
        """Record one use. None if allowed, else seconds until the next use is allowed."""
        now = self._now()
        with self._lock:
            q = self._hits.setdefault(key, collections.deque())
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return max(0.0, self.window - (now - q[0]))
            q.append(now)
            return None


class QueryCounter:
    """Searches per device per UTC day, in a small JSON file (0600). Never the query text."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("days"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": 1, "days": {}}

    def read(self) -> dict:
        with self._lock:
            return self._load()["days"]

    def add(self, device: str, now: float, field: str = "searches") -> None:
        day = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            data = self._load()
            days = data["days"]
            entry = days.setdefault(day, {}).setdefault(device, {})
            entry[field] = int(entry.get(field, 0)) + 1
            cutoff = datetime.datetime.fromtimestamp(
                now - COUNTS_KEEP_DAYS * 86400, datetime.timezone.utc).strftime("%Y-%m-%d")
            for d in [d for d in days if d < cutoff]:
                del days[d]
            directory = os.path.dirname(self.path) or "."
            _ensure_private_dir(directory)
            fd, tmp = tempfile.mkstemp(prefix=".query-counts-", suffix=".tmp", dir=directory)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=1, sort_keys=True)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)   # our own temp file
                except OSError:
                    pass
                raise


# ------------------------------------------------------------------ the index
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    agent_id TEXT,
    subagent INTEGER NOT NULL DEFAULT 0,
    cwd TEXT,
    department TEXT,
    inode INTEGER, size INTEGER, mtime_ns INTEGER,
    offset INTEGER NOT NULL DEFAULT 0,
    head_hash TEXT,
    lines INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_id TEXT,
    subagent INTEGER NOT NULL DEFAULT 0,
    department TEXT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id);
CREATE INDEX IF NOT EXISTS messages_path ON messages(path);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""


def fts5_available() -> bool:
    try:
        c = sqlite3.connect(":memory:")
        try:
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        finally:
            c.close()
        return True
    except sqlite3.Error:
        return False


class SearchIndex:
    """Transcript index for one server. Thread-safe (one lock around the connection)."""

    def __init__(self, root: str = DEFAULT_ROOT, search_dir: str = DEFAULT_SEARCH_DIR,
                 departments=None, retention_days: float = RETENTION_DAYS,
                 now: Callable[[], float] = time.time, audit_log=None, server: str = "",
                 rate_limit: int = RATE_LIMIT, rate_window: float = RATE_WINDOW_S):
        """`departments`: a list of readers.departments.Department, a path to the departments
        JSON file, a callable returning the current list (AP2: the runtime's, read again at
        every `update()`, and rows are re-tagged when it changes), or None (department stays
        empty). `audit_log`: an object with `.append(dict)`
        (audit.AuditLog); None uses the default audit log."""
        self.root = os.path.expanduser(root)
        self.search_dir = os.path.expanduser(search_dir)
        self.db_path = os.path.join(self.search_dir, DB_NAME)
        self.retention_s = float(retention_days) * 86400.0
        self._now = now
        self._audit = audit_log
        self.server = server
        self._departments_src = departments
        self._departments = None
        self._dept_key = None          # what the rows were last tagged with (callable source)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._db_ino: Optional[int] = None
        self.limiter = RateLimiter(rate_limit, rate_window, now)
        self.transcript_limiter = RateLimiter(TRANSCRIPT_RATE_LIMIT, TRANSCRIPT_RATE_WINDOW_S, now)
        self.counter = QueryCounter(os.path.join(self.search_dir, COUNTS_NAME))
        self.rebuilds = 0           # times the database was (re)created; tests read it
        self.last_problem: Optional[str] = None

    # -- departments
    def _depts(self):
        if self._departments is None:
            src = self._departments_src
            if src is None:
                self._departments = []
            elif callable(src):
                try:
                    self._departments = list(src() or [])
                except Exception as e:      # a broken source must not stop indexing
                    self.last_problem = "departments: %s" % type(e).__name__
                    self._departments = []
            elif isinstance(src, (str, os.PathLike)):
                try:
                    self._departments = load_departments(os.path.expanduser(str(src)))
                except DepartmentError as e:
                    self.last_problem = "departments: %s" % e
                    self._departments = []
            else:
                self._departments = list(src)
        return self._departments

    def _department_for(self, cwd: Optional[str]) -> Optional[str]:
        if not cwd:
            return None
        return match_department(self._depts(), cwd=cwd)

    # -- database
    def _connect(self) -> sqlite3.Connection:
        _ensure_private_dir(self.search_dir)
        _ensure_private_file(self.db_path)
        conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            # Deleted rows (retention, re-index, format rebuild) are overwritten, not left behind.
            conn.execute("PRAGMA secure_delete=ON")
            row = conn.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                raise sqlite3.DatabaseError("quick_check: %s" % (row[0] if row else "no answer"))
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            if tables and 1 <= version < SCHEMA_VERSION:
                self._empty_old_format(conn, version)
                tables = 0
            elif tables and version != SCHEMA_VERSION:
                raise sqlite3.DatabaseError("schema version %s" % version)
            if not tables:
                self.rebuilds += 1
            conn.executescript(_SCHEMA)
            conn.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
            conn.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH '\"x\"'")
        except BaseException:
            conn.close()
            raise
        return conn

    def _empty_old_format(self, conn: sqlite3.Connection, version: int) -> None:
        """An index of an older format: drop everything in it and VACUUM, so no old raw text
        (which may hold secrets the new format drops) survives in the file; the caller then
        recreates the schema and the next update() re-reads every transcript."""
        conn.execute("BEGIN")
        for trig in ("messages_ai", "messages_ad"):
            conn.execute("DROP TRIGGER IF EXISTS %s" % trig)
        for table in ("messages_fts", "messages", "files", "meta"):
            conn.execute("DROP TABLE IF EXISTS %s" % table)
        conn.execute("COMMIT")
        left = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone()[0]
        if left:
            raise sqlite3.DatabaseError("old index format %s: unexpected objects" % version)
        conn.execute("VACUUM")
        self.last_problem = "index format %s is old, rebuilding as format %s" % (
            version, SCHEMA_VERSION)

    def _set_aside(self) -> None:
        """Move an unusable database out of the way (kept as index.db.corrupt for a human)."""
        for suffix in ("", "-journal", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.replace(p, self.db_path + ".corrupt" + suffix)

    def _db(self) -> sqlite3.Connection:
        """The open connection; reopens (and so rebuilds) if the file vanished or was replaced."""
        if self._conn is not None:
            try:
                ino = os.stat(self.db_path).st_ino
            except OSError:
                ino = None
            if ino is not None and ino == self._db_ino:
                return self._conn
            self._conn.close()
            self._conn = None
        try:
            conn = self._connect()
        except sqlite3.DatabaseError as e:
            self.last_problem = "index unusable, rebuilding: %s" % e
            self._set_aside()
            conn = self._connect()
        self._conn = conn
        self._db_ino = os.stat(self.db_path).st_ino
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- indexing
    def _transcript_files(self) -> List[Tuple[str, str, Optional[str], bool]]:
        """(path, session_id, agent_id, is_subagent) for every transcript under the root."""
        out = []
        try:
            projects = sorted(os.listdir(self.root))
        except OSError:
            return out
        for proj in projects:
            pdir = os.path.join(self.root, proj)
            if not os.path.isdir(pdir) or os.path.islink(pdir):
                continue
            try:
                names = sorted(os.listdir(pdir))
            except OSError:
                continue
            for name in names:
                path = os.path.join(pdir, name)
                if name.endswith(".jsonl") and os.path.isfile(path) and not os.path.islink(path):
                    out.append((path, name[:-6], None, False))
                elif os.path.isdir(path) and not os.path.islink(path):
                    sdir = os.path.join(path, "subagents")
                    try:
                        subs = sorted(os.listdir(sdir))
                    except OSError:
                        continue
                    for sub in subs:
                        sp = os.path.join(sdir, sub)
                        if sub.endswith(".jsonl") and os.path.isfile(sp) and not os.path.islink(sp):
                            aid = sub[:-6]
                            aid = aid[len("agent-"):] if aid.startswith("agent-") else aid
                            out.append((sp, name, aid, True))
        return out

    @staticmethod
    def _head_hash(fh, length: int) -> str:
        fh.seek(0)
        return hashlib.sha256(fh.read(min(length, HEAD_HASH_BYTES))).hexdigest()

    def update(self) -> dict:
        """Bring the index up to date with the transcripts and apply retention. Returns counts."""
        with self._lock:
            started = time.monotonic()
            conn = self._db()
            now = self._now()
            cutoff = now - self.retention_s
            stats = {"files": 0, "files_read": 0, "reindexed": 0, "rows_added": 0,
                     "rows_dropped": 0, "files_dropped": 0, "secret_lines_dropped": 0}
            if callable(self._departments_src):
                self._departments = None                   # read the current list again
                self._retag(conn)
            known = {r[0]: r for r in conn.execute(
                "SELECT path, inode, size, mtime_ns, offset, head_hash, cwd, department, lines "
                "FROM files")}
            seen = set()
            for path, session_id, agent_id, is_sub in self._transcript_files():
                seen.add(path)
                stats["files"] += 1
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                rec = known.get(path)
                if rec is not None and rec[1] == st.st_ino and rec[2] == st.st_size \
                        and rec[3] == st.st_mtime_ns:
                    continue
                self._index_file(conn, path, session_id, agent_id, is_sub, st, rec, cutoff, stats)
            for path in set(known) - seen:   # transcript gone: drop its rows (file untouched)
                conn.execute("BEGIN")
                conn.execute("DELETE FROM messages WHERE path=?", (path,))
                conn.execute("DELETE FROM files WHERE path=?", (path,))
                conn.execute("COMMIT")
                stats["files_dropped"] += 1
            conn.execute("BEGIN")
            cur = conn.execute("DELETE FROM messages WHERE ts < ?", (cutoff,))
            stats["rows_dropped"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('indexed_at', ?)",
                         (repr(now),))
            conn.execute("COMMIT")
            stats["seconds"] = round(time.monotonic() - started, 3)
            return stats

    def _retag(self, conn) -> None:
        """When the departments list changed, set each file's department again from its cwd."""
        depts = self._depts()
        key = repr([(d.id, tuple(d.workspaces), d.folder, d.server_id) for d in depts])
        if key == self._dept_key:
            return
        self._dept_key = key
        rows = conn.execute("SELECT path, cwd, department FROM files").fetchall()
        changed = []
        for path, cwd, old in rows:
            new = self._department_for(cwd)
            if new != old:
                changed.append((new, path))
        if not changed:
            return
        conn.execute("BEGIN")
        for dept, path in changed:
            conn.execute("UPDATE files SET department=? WHERE path=?", (dept, path))
            conn.execute("UPDATE messages SET department=? WHERE path=?", (dept, path))
        conn.execute("COMMIT")

    def _index_file(self, conn, path, session_id, agent_id, is_sub, st, rec, cutoff, stats):
        try:
            fh = open(path, "rb")
        except OSError:
            return
        with fh:
            offset, cwd, dept, lines = 0, None, None, 0
            if rec is not None:
                old_ino, old_size, old_offset, old_hash = rec[1], rec[2], rec[4], rec[5]
                same = (old_ino == st.st_ino and st.st_size >= old_offset
                        and (old_offset == 0 or self._head_hash(fh, old_offset) == old_hash))
                if same:
                    offset, cwd, dept, lines = old_offset, rec[6], rec[7], rec[8]
                else:
                    stats["reindexed"] += 1
                    conn.execute("BEGIN")
                    conn.execute("DELETE FROM messages WHERE path=?", (path,))
                    conn.execute("DELETE FROM files WHERE path=?", (path,))
                    conn.execute("COMMIT")
            stats["files_read"] += 1
            end = st.st_size
            fallback_ts = st.st_mtime
            if offset == 0 and st.st_mtime < cutoff:
                # Every line is older than the window: record the file as read, index nothing.
                offset = self._last_newline(fh, end)
                lines = 0
                end = offset
            fh.seek(offset)
            pos = offset
            batch = []
            conn.execute("BEGIN")
            try:
                while pos < end:
                    raw = fh.readline(end - pos)
                    if not raw or not raw.endswith(b"\n"):
                        break   # partial last line: wait for the rest
                    pos += len(raw)
                    lines += 1
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if cwd is None and isinstance(obj.get("cwd"), str):
                        cwd = obj["cwd"]
                        dept = self._department_for(cwd)
                    found = extract_message(obj)
                    if found is None:
                        continue
                    ts = parse_ts(obj.get("timestamp"))
                    if ts is None:
                        ts = fallback_ts
                    if ts < cutoff:
                        continue
                    # Defence in depth: secret-looking lines never enter the index (results
                    # are filtered again when read).
                    text, dropped = drop_secret_lines(found[1])
                    stats["secret_lines_dropped"] += dropped
                    if not text:
                        continue
                    batch.append((path, session_id, agent_id, 1 if is_sub else 0, dept, ts,
                                  found[0], text))
                    if len(batch) >= READ_CHUNK_LINES:
                        conn.executemany(
                            "INSERT INTO messages(path, session_id, agent_id, subagent, "
                            "department, ts, role, text) VALUES (?,?,?,?,?,?,?,?)", batch)
                        stats["rows_added"] += len(batch)
                        batch = []
                if batch:
                    conn.executemany(
                        "INSERT INTO messages(path, session_id, agent_id, subagent, department, "
                        "ts, role, text) VALUES (?,?,?,?,?,?,?,?)", batch)
                    stats["rows_added"] += len(batch)
                head = self._head_hash(fh, pos) if pos else None
                conn.execute(
                    "INSERT OR REPLACE INTO files(path, session_id, agent_id, subagent, cwd, "
                    "department, inode, size, mtime_ns, offset, head_hash, lines) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (path, session_id, agent_id, 1 if is_sub else 0, cwd, dept, st.st_ino,
                     st.st_size, st.st_mtime_ns, pos, head, lines))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _last_newline(fh, end: int) -> int:
        """Offset just after the last newline before `end` (0 if none)."""
        pos = end
        step = 65536
        while pos > 0:
            start = max(0, pos - step)
            fh.seek(start)
            chunk = fh.read(pos - start)
            i = chunk.rfind(b"\n")
            if i >= 0:
                return start + i + 1
            pos = start
        return 0

    # -- queries
    def indexed_at(self) -> Optional[float]:
        with self._lock:
            row = self._db().execute("SELECT value FROM meta WHERE key='indexed_at'").fetchone()
        return float(row[0]) if row else None

    def stats(self) -> dict:
        with self._lock:
            conn = self._db()
            rows = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            sessions = conn.execute(
                "SELECT count(DISTINCT session_id) FROM messages").fetchone()[0]
            files = conn.execute("SELECT count(*) FROM files").fetchone()[0]
        return {"rows": rows, "sessions": sessions, "files": files}

    def _check_rate(self, device: str) -> None:
        wait = self.limiter.check(device)
        if wait is not None:
            try:
                self.counter.add(device, self._now(), "rate_limited")
            except OSError:
                pass
            raise RateLimited(device, wait)
        self.counter.add(device, self._now(), "searches")

    def search(self, query: str, filters: Optional[dict] = None, device: Optional[str] = None,
               limit: int = DEFAULT_LIMIT, offset: int = 0) -> dict:
        """Search this server's transcripts. Raises RateLimited or SearchError.

        Returns {"hits": [...], "hidden": N, "total": visible matches, "offset", "limit",
        "next_offset" (or None), "truncated" (more than MAX_SCAN matches), "indexed_at"}.
        Each hit: session_id, department, time (ISO), ts, role, subagent, agent_id, snippet.
        """
        device = str(device or "unknown")
        self._check_rate(device)
        filters = dict(filters or {})
        unknown = set(filters) - FILTER_KEYS
        if unknown:
            raise SearchError("unknown filters: %s" % ", ".join(sorted(unknown)))
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise SearchError("limit must be a positive integer")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise SearchError("offset must be a non-negative integer")
        limit = min(limit, MAX_LIMIT)
        expr, terms = build_match_query(query)
        empty = {"hits": [], "hidden": 0, "total": 0, "offset": offset, "limit": limit,
                 "next_offset": None, "truncated": False}
        where = ["messages_fts MATCH ?"]
        args: List[object] = [expr]
        dept = filters.get("department")
        if dept is not None:
            where.append("m.department = ?")
            args.append(str(dept))
        sess = filters.get("session")
        if sess is not None:
            if not isinstance(sess, str) or not _SESSION_ID_RE.match(sess):
                raise SearchError("bad session id")
            where.append("m.session_id = ?")
            args.append(sess)
        role = filters.get("role")
        if role is not None:
            if role not in ROLES:
                raise SearchError("role must be user or assistant")
            where.append("m.role = ?")
            args.append(role)
        since = _to_epoch(filters.get("since"))
        until = _to_epoch(filters.get("until"), end_of_day=True)
        if since is not None:
            where.append("m.ts >= ?")
            args.append(since)
        if until is not None:
            where.append("m.ts < ?")
            args.append(until)
        subs = filters.get("subagents", True)
        if not isinstance(subs, bool):
            raise SearchError("subagents must be true or false")
        if not subs:
            where.append("m.subagent = 0")
        if expr is None:
            empty["indexed_at"] = _iso(self.indexed_at())
            return empty
        sql = ("SELECT m.id, m.session_id, m.department, m.ts, m.role, m.subagent, m.agent_id, "
               "m.text FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid WHERE "
               + " AND ".join(where) + " ORDER BY m.ts DESC, m.id DESC LIMIT ?")
        args.append(MAX_SCAN + 1)
        with self._lock:
            conn = self._db()
            try:
                rows = conn.execute(sql, args).fetchall()
            except sqlite3.OperationalError as e:
                raise SearchError("query failed: %s" % e)
            indexed = conn.execute("SELECT value FROM meta WHERE key='indexed_at'").fetchone()
        truncated = len(rows) > MAX_SCAN
        rows = rows[:MAX_SCAN]
        visible = []
        hidden = 0
        for r in rows:
            text = r[7]
            if looks_secret(text) or any(secret_line_flags(text.split("\n"), looks_secret)):
                hidden += 1
                continue
            snippet = make_snippet(text, terms)
            if looks_secret(snippet):
                hidden += 1
                continue
            visible.append((r, snippet))
        page = visible[offset:offset + limit]
        hits = [{"session_id": r[1], "department": r[2], "time": _iso(r[3]), "ts": r[3],
                 "role": r[4], "subagent": bool(r[5]), "agent_id": r[6], "snippet": snip,
                 "server": self.server or None}
                for r, snip in page]
        nxt = offset + limit if offset + limit < len(visible) else None
        return {"hits": hits, "hidden": hidden, "total": len(visible), "offset": offset,
                "limit": limit, "next_offset": nxt, "truncated": truncated,
                "indexed_at": _iso(float(indexed[0])) if indexed else None}

    # -- open a transcript (Tier 1, logged)
    def _find_session_files(self, session_id: str) -> Tuple[Optional[str], List[Tuple[str, str]]]:
        main = None
        subs = []
        for path, sid, aid, is_sub in self._transcript_files():
            if sid != session_id:
                continue
            if is_sub:
                subs.append((path, aid))
            else:
                main = path
        return main, subs

    def open_transcript(self, session_id: str, device: Optional[str],
                        include_subagents: bool = False, *, before: Optional[str] = None,
                        after: Optional[str] = None,
                        limit: int = TRANSCRIPT_DEFAULT_MESSAGES) -> dict:
        """One page of the session's user/assistant messages with secret-looking lines cut.

        Bounded (SR1 F5): at most `limit` messages (1 to TRANSCRIPT_MAX_MESSAGES) and about
        TRANSCRIPT_MAX_BYTES read per call, whatever the file's size. Without a cursor the newest
        page is returned; pass `before_cursor` back as `before` for older messages and
        `after_cursor` as `after` for newer ones (also those appended since). Rate-limited per
        device (TranscriptRateLimited).

        Writes a `transcript_open` audit line (session, device) before anything is returned;
        if the audit line cannot be written, raises audit.AuditError and returns nothing.
        Raises SearchError for a malformed session id, CursorError for a bad cursor or limit,
        KeyError if no such transcript, NotAvailable if it is older than the retention window.
        """
        device = str(device or "unknown")
        if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
            raise SearchError("bad session id")
        if before is not None and after is not None:
            raise CursorError("give before or after, not both")
        if isinstance(limit, bool) or not isinstance(limit, int) \
                or not 1 <= limit <= TRANSCRIPT_MAX_MESSAGES:
            raise CursorError("limit must be 1 to %d" % TRANSCRIPT_MAX_MESSAGES)
        direction = "after" if after is not None else "before"
        cursor = _decode_cursor(after if after is not None else before) \
            if (before is not None or after is not None) else None
        wait = self.transcript_limiter.check(device)
        if wait is not None:
            try:
                self.counter.add(device, self._now(), "transcript_rate_limited")
            except OSError:
                pass
            raise TranscriptRateLimited(device, wait)
        main, subs = self._find_session_files(session_id)
        cutoff = self._now() - self.retention_s
        found = main is not None
        expired = False
        page = {"messages": [], "older_cut": 0, "before": None, "after": None, "partial": False,
                "skipped_subagents": 0}
        if found:
            try:
                main_mtime = os.stat(main).st_mtime
            except OSError:
                main_mtime = None
            files = [("m", main)]
            if include_subagents:
                subs = [(p, a) for p, a in subs if a is not None and _AID_RE.match(str(a))]
                if len(subs) > TRANSCRIPT_MAX_SUBAGENT_FILES:
                    page["skipped_subagents"] = len(subs) - TRANSCRIPT_MAX_SUBAGENT_FILES
                    subs = sorted(subs, key=lambda pa: _mtime(pa[0]), reverse=True)
                    subs = subs[:TRANSCRIPT_MAX_SUBAGENT_FILES]
                files += [("s:" + str(a), p) for p, a in sorted(subs, key=lambda pa: pa[1])]
            page.update(_read_page(files, cursor, direction, limit, cutoff, main_mtime or 0.0))
            if cursor is None and not page["messages"]:
                # Retention window (decision 14.21), judged by the messages' timestamps: the
                # newest page is read first, so no message inside the window means none is.
                expired = page["older_cut"] > 0 or main_mtime is None or main_mtime < cutoff
        messages = page["messages"] if not expired else []
        hidden_lines = sum(m["text"].split("\n").count(HIDDEN_LINE) for m in messages)
        if found:
            with self._lock:
                row = self._db().execute("SELECT department FROM files WHERE path=?",
                                         (main,)).fetchone()
            dept = row[0] if row else None
        else:
            dept = None
        record = {"event": "transcript_open", "action": "transcript_open", "session": session_id,
                  "device": device, "server": self.server or None, "department": dept,
                  "department_id": dept, "tier": 1,
                  "result": ("not_found" if not found else
                             "not_available" if expired else "opened"),
                  "subagents": bool(include_subagents),
                  "page": "first" if cursor is None else direction}
        if self._audit is not None:
            self._audit.append(record)
        else:
            _audit.append(record)
        if not found:
            raise KeyError(session_id)
        if expired:
            raise NotAvailable(session_id)
        return {"session_id": session_id, "department": dept, "server": self.server or None,
                "messages": messages, "hidden_lines": hidden_lines,
                "older_messages_cut": page["older_cut"], "limit": limit,
                "before_cursor": page["before"], "after_cursor": page["after"],
                "partial": page["partial"], "subagent_files_skipped": page["skipped_subagents"]}


# ------------------------------------------------------------------ bounded transcript reading
def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _encode_cursor(offsets: Dict[str, int]) -> str:
    raw = json.dumps(offsets, separators=(",", ":"), sort_keys=True).encode("ascii")
    return "c1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(text) -> Dict[str, int]:
    """{file key: byte offset}. File keys: "m" (the main file), "s:<agent id>"."""
    if not isinstance(text, str) or not text.startswith("c1.") \
            or len(text) > TRANSCRIPT_MAX_CURSOR_CHARS:
        raise CursorError("bad cursor")
    body = text[3:]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        data = json.loads(raw.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        raise CursorError("bad cursor")
    if not isinstance(data, dict) or "m" not in data \
            or len(data) > TRANSCRIPT_MAX_SUBAGENT_FILES + 1:
        raise CursorError("bad cursor")
    for k, v in data.items():
        if not (k == "m" or (k.startswith("s:") and _AID_RE.match(k[2:]))):
            raise CursorError("bad cursor")
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise CursorError("bad cursor")
    return data


def _lines_backward(fh, end: int, budget: int):
    """Yield (start, end, bytes or None) for the lines before byte `end`, newest first.

    A line's bytes include its newline; the first one yielded may lack it (an unfinished last
    line, or `end` inside a line). Lines longer than TRANSCRIPT_MAX_LINE_BYTES give None and
    are never held. Stops after the line that uses up `budget`; scanning past one long line
    stops after TRANSCRIPT_SKIP_BYTES more, yielding (stop position, end, None)."""
    pos, line_end, buf, dropping, used = end, end, b"", False, 0
    while pos > 0:
        n = min(_READ_CHUNK, pos)
        fh.seek(pos - n)
        chunk = fh.read(n)
        if len(chunk) != n:            # the file shrank under us: stop here
            return
        pos -= n
        used += n
        data = chunk if dropping else chunk + buf
        base = pos
        while True:
            hi = line_end - 1 - base   # this line's own newline is at line_end - 1
            k = data.rfind(b"\n", 0, hi) if hi > 0 else -1
            if k < 0:
                break
            start = base + k + 1
            yield start, line_end, (None if dropping else data[k + 1:line_end - base])
            line_end, dropping = start, False
            if used >= budget:
                return
        if dropping:
            if used >= budget + TRANSCRIPT_SKIP_BYTES:
                yield pos, line_end, None
                return
        else:
            buf = data[:line_end - base]
            if len(buf) > TRANSCRIPT_MAX_LINE_BYTES:
                buf, dropping = b"", True
    if line_end > 0:
        yield 0, line_end, (None if dropping else buf)


def _lines_forward(fh, start: int, budget: int):
    """Yield (start, end, bytes or None) for the complete lines from byte `start`, oldest first.
    An unfinished last line is not yielded. Long lines and the budget as in _lines_backward;
    a scan stopped inside a long line yields (line start, stop position, None)."""
    fh.seek(start)
    pos, line_start, buf, dropping, used = start, start, b"", False, 0
    while True:
        chunk = fh.read(_READ_CHUNK)
        if not chunk:
            return
        used += len(chunk)
        if dropping:
            data, dbase = chunk, pos
        else:
            data, dbase = buf + chunk, line_start
        pos += len(chunk)
        while True:
            k = data.find(b"\n", max(0, line_start - dbase))
            if k < 0:
                break
            end = dbase + k + 1
            yield line_start, end, (None if dropping else data[line_start - dbase:k + 1])
            line_start, dropping = end, False
            if used >= budget:
                return
        if dropping:
            if used >= budget + TRANSCRIPT_SKIP_BYTES:
                yield line_start, pos, None
                return
        else:
            buf = data[line_start - dbase:]
            if len(buf) > TRANSCRIPT_MAX_LINE_BYTES:
                buf, dropping = b"", True


def _parse_message(data: bytes, agent_id: Optional[str]) -> Optional[dict]:
    if not data or not data.endswith(b"\n"):
        return None
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    found = extract_message(obj)
    if found is None:
        return None
    ts = parse_ts(obj.get("timestamp"))
    return {"time": _iso(ts), "ts": ts, "role": found[0], "agent_id": agent_id,
            "subagent": agent_id is not None, "text": hide_secret_lines(found[1])}


def _read_page(files, cursor, direction, limit, cutoff, fallback_ts):
    """Read one page from `files` [(key, path)], newest first (`before`) or oldest first
    (`after`), merged by time across the files. `cursor` {key: offset} or None (newest page).

    Each file gets its share of TRANSCRIPT_MAX_BYTES and keeps at most `limit` messages. A file
    whose share ran out before it had `limit` messages sets a horizon: messages from other
    files beyond it wait for the next page, so pages stay in time order. Within a file messages
    are taken only as an unbroken run from the cursor, so nothing is skipped or repeated.
    Messages older than `cutoff` (the retention window) end a backward read and are skipped
    by a forward one; both are counted.
    """
    back = direction == "before"
    share = max(TRANSCRIPT_MAX_BYTES // max(1, len(files)), TRANSCRIPT_MIN_FILE_BYTES)

    def when(m):
        return m["ts"] if m["ts"] is not None else fallback_ts

    per = []
    older_cut = 0
    for key, path in files:
        aid = None if key == "m" else key[2:]
        st = {"key": key, "msgs": [], "budget_stopped": False, "done": False}
        try:
            fh = open(path, "rb")
        except OSError:
            continue
        with fh:
            size = os.fstat(fh.fileno()).st_size
            if cursor is None:
                start = size
            elif key in cursor:
                start = min(cursor[key], size)
            else:                      # a file that appeared after the cursor was made
                start = 0
            st["start"] = start
            st["tail"] = start         # where the next `after` read of this file begins
            scan = start
            if back:
                gen = _lines_backward(fh, start, share)
            else:
                gen = _lines_forward(fh, start, share)
            stopped = False
            first = True
            for a, b, data in gen:
                if back and first and cursor is None and data is not None \
                        and not data.endswith(b"\n"):
                    st["tail"] = a      # an unfinished last line: read it when it is done
                first = False
                scan = a if back else b
                m = _parse_message(data, aid)
                if m is None:
                    continue
                m["_a"], m["_b"] = a, b
                if when(m) < cutoff:
                    older_cut += 1
                    if back:
                        st["done"] = stopped = True
                        break
                    continue
                st["msgs"].append(m)
                if len(st["msgs"]) >= limit:
                    stopped = True
                    break
            if back and scan == 0:
                st["done"] = True      # reached the file's start (also when `limit` did)
            elif not stopped:
                if (not back and scan >= _complete_end(fh, size)):
                    st["done"] = True
                else:
                    st["budget_stopped"] = True
            st["scan"] = scan
        per.append(st)

    horizon = None
    for st in per:
        if st["budget_stopped"] and st["msgs"]:
            edge = when(st["msgs"][-1])
            if horizon is None or (edge > horizon if back else edge < horizon):
                horizon = edge
    cands = []
    for i, st in enumerate(per):
        for j, m in enumerate(st["msgs"]):
            if horizon is None or (when(m) >= horizon if back else when(m) <= horizon):
                cands.append((when(m), i, j))
    cands.sort(key=lambda c: (c[0], c[1], -c[2] if back else c[2]), reverse=back)
    chosen = set((i, j) for _, i, j in cands[:limit])

    out, new_pos, more = [], {}, False
    for i, st in enumerate(per):
        run = 0
        while run < len(st["msgs"]) and (i, run) in chosen:
            run += 1
        taken = st["msgs"][:run]
        out.extend(taken)
        if run == len(st["msgs"]):
            pos = st["scan"]           # everything read in this file is on the page
        elif taken:
            pos = taken[-1]["_a"] if back else taken[-1]["_b"]
        else:
            pos = st["start"]
        finished = st["done"] and run == len(st["msgs"])
        if back and finished:
            pos = 0
        if not finished:
            more = True
        new_pos[st["key"]] = pos
        st["pos"] = pos
    out.sort(key=lambda m: (m["ts"] is None, m["ts"] or 0.0))
    for m in out:
        del m["_a"], m["_b"]

    if back:
        before = _encode_cursor(new_pos) if more else None
        if cursor is None:
            after = _encode_cursor({st["key"]: st["tail"] for st in per})
        else:
            after = _encode_cursor({st["key"]: st["start"] for st in per})
    else:
        before = _encode_cursor({st["key"]: st["start"] for st in per})
        after = _encode_cursor(new_pos)
    return {"messages": out, "older_cut": older_cut, "before": before, "after": after,
            "partial": any(st["budget_stopped"] for st in per)}


def _complete_end(fh, size: int) -> int:
    """The end of the file's last complete line (an unfinished last line is not counted)."""
    if size == 0:
        return 0
    pos = size
    while pos > 0:
        n = min(_READ_CHUNK, pos)
        fh.seek(pos - n)
        chunk = fh.read(n)
        k = chunk.rfind(b"\n")
        if k >= 0:
            return pos - n + k + 1
        pos -= n
        if size - pos > TRANSCRIPT_MAX_LINE_BYTES + TRANSCRIPT_SKIP_BYTES:
            return pos
    return 0
