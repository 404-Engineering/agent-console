"""Kanban reader (plan section 3, BriefCard; decisions 14.19 and 14.20).

One card per ``<agents_root>/<dept>/briefs/*.md``. Read-only, standard library only.
The only subprocess is ``git -C <repo> cat-file -e <hash>^{commit}``, and only when
a repo path is configured.

Columns, in board order: Brief written, Running, Waiting on you, Done,
Committed or pushed. A card is placed by the highest rule that applies:

  committed   the report names a hash that exists in a configured repo
  done        a report file exists
  waiting     an open WaitingItem from the same department names the brief
  running     a progress file exists, or a live session matches, and no report
  written     otherwise

``placement_guessed`` is true when a file link was made by name-prefix matching
rather than the exact ``notes/<brief>-progress.md`` / ``-report.md`` names or a
spawn record, or when the card has no engineer id and no evidence at all (the
reader can't place it). Until the spawn convention (14.19) is adopted that is
the normal state of many cards.
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

COLUMNS = ("Brief written", "Running", "Waiting on you", "Done", "Committed or pushed")

_ENG_TOKEN = re.compile(r"^[a-z]\d+[a-z]?$")
_HEADING_ENG = re.compile(r"(?:—|--|-)\s*engineer\s+([A-Za-z]\d+[a-z]?)\b", re.I)
_HEADING_BRIEF = re.compile(r"^Brief\s+([A-Za-z]\d+[a-z]?)\b", re.I)
_HEADING_AC = re.compile(r"^Agent Console\s+([A-Za-z]\d+[a-z]?)\b", re.I)
_MODEL_LINE = re.compile(r"^\s*[*_]*Model[*_]*\s*:\s*(.+)$", re.I | re.M)
_MODEL_ID = re.compile(r"claude-[a-z0-9][a-z0-9.-]*[a-z0-9]")
_HASH = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])")
_MAX_HASHES = 20
_MAX_BRIEF_BYTES = 256 * 1024


def _iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@dataclass
class BriefCard:
    id: str
    name: str
    title: str
    department: str
    project: Optional[str]
    model: Optional[str]
    engineer: Optional[str]
    brief_path: str
    column: str = "Brief written"
    placement_guessed: bool = False
    progress_file: Optional[str] = None
    progress_guessed: bool = False
    report_file: Optional[str] = None
    report_guessed: bool = False
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    times_guessed: bool = False
    updated_at: float = 0.0
    waiting_item: Optional[str] = None
    session: Optional[str] = None
    commit: Optional[str] = None
    exit_code: Optional[int] = None
    malformed: Optional[str] = None
    reasons: list = field(default_factory=list)

    def to_dict(self):
        from ..prompt_parse import mask_secrets     # SR1 F8: titles come from agent-written files
        return {
            "id": self.id, "name": self.name, "title": mask_secrets(self.title)[0],
            "department": self.department, "project": self.project,
            "model": self.model, "engineer": self.engineer,
            "column": self.column, "placement_guessed": self.placement_guessed,
            "brief_file": self.brief_path,
            "progress_file": self.progress_file, "progress_guessed": self.progress_guessed,
            "report_file": self.report_file, "report_guessed": self.report_guessed,
            "started_at": _iso(self.started_at), "finished_at": _iso(self.finished_at),
            "times_guessed": self.times_guessed, "updated_at": _iso(self.updated_at),
            "waiting_item": self.waiting_item, "session": self.session,
            "commit": self.commit, "exit_code": self.exit_code,
            "malformed": self.malformed, "reasons": list(self.reasons),
        }


@dataclass
class Board:
    cards: list
    problems: list  # [(path, reason)]

    def filtered(self, project=None, department=None):
        return [c for c in self.cards
                if (project is None or c.project == project)
                and (department is None or c.department == department)]

    def columns(self, project=None, department=None):
        """{column: [cards newest first]} with every column present, in board order."""
        out = {name: [] for name in COLUMNS}
        for c in sorted(self.filtered(project, department),
                        key=lambda c: (c.updated_at, c.id), reverse=True):
            out[c.column].append(c)
        return out

    def to_dict(self, project=None, department=None):
        cols = self.columns(project, department)
        shown = self.filtered(project, department)
        return {
            "columns": [{"name": n, "count": len(cs), "cards": [c.to_dict() for c in cs]}
                        for n, cs in cols.items()],
            "projects": sorted({c.project for c in self.cards if c.project}),
            "departments": sorted({c.department for c in self.cards}),
            "total": len(shown),
            "problems": [{"path": p, "reason": r} for p, r in self.problems],
        }


# ---- parsing ---------------------------------------------------------------

def _read_text(path):
    with open(path, "rb") as f:
        raw = f.read(_MAX_BRIEF_BYTES + 1)
    return raw[:_MAX_BRIEF_BYTES].decode("utf-8")


def _title_and_engineer(text, name):
    title = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip()
            break
    engineer = None
    if title:
        for rx in (_HEADING_ENG, _HEADING_BRIEF, _HEADING_AC):
            m = rx.search(title) if rx is _HEADING_ENG else rx.match(title)
            if m:
                engineer = m.group(1).lower()
                break
    return (title or None), engineer


def parse_model(text):
    m = _MODEL_LINE.search(text)
    if not m:
        return None
    line = m.group(1)
    mid = _MODEL_ID.search(line)
    if mid:
        return mid.group(0)
    first = re.split(r"\.(?:\s|$)|[(,;]|\s{2,}", line.replace("`", "").replace("*", ""), maxsplit=1)[0]
    first = first.strip()
    return first or None


def _name_tokens(name):
    return name.split("-")


def _engineer_from_name(tokens):
    for t in tokens:
        if _ENG_TOKEN.match(t):
            return t
    return None


def _project_from_tokens(tokens):
    for i, t in enumerate(tokens):
        if i > 0 and _ENG_TOKEN.match(t):
            return "-".join(tokens[:i])
    return None


# ---- spawns (B2b's spawns.py does the parsing) ----------------------------

def _read_spawns(notes_dir):
    """{brief file name: {"ts", "model", "child_id", "report", "code", "exit_ts"}} (times are epoch
    seconds). The latest record naming a brief wins."""
    from .. import spawns as _spawns
    out = {}
    for rec in _spawns.load_spawns(os.path.join(notes_dir, "spawns.jsonl")).records:
        if not rec.brief:
            continue
        out[os.path.basename(rec.brief)] = {
            "ts": rec.ts, "model": rec.model, "child_id": rec.child_id, "report": rec.report,
            "code": rec.exit_code if rec.exited else None,
            "exit_ts": rec.exit_ts if rec.exited else None,
        }
    return out


_REFERENCE_LINE = re.compile(r"^\s*[*_]*Kind[*_]*\s*:\s*[*_]*reference\b", re.I | re.M)


def is_reference_brief(fname, text):
    """Rule and helper briefs that are read by engineers but are not work items:
    files named ``*-common.md`` and briefs with a ``Kind: reference`` line."""
    return fname.endswith("-common.md") or bool(_REFERENCE_LINE.search(text or ""))


def _parse_ts(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# ---- file matching ----------------------------------------------------------

def _find_note(notes_dir, name, tokens, suffix, listing):
    """Return (filename, guessed) for notes/<name>-<suffix>.md or the longest
    name-prefix match (``a-b-c`` then ``a-b``, never dropping below the engineer-id token)."""
    exact = "%s-%s.md" % (name, suffix)
    if exact in listing:
        return exact, False
    eng_idx = next((i for i, t in enumerate(tokens) if i > 0 and _ENG_TOKEN.match(t)), None)
    if eng_idx is None:
        return None, False
    for end in range(len(tokens) - 1, eng_idx, -1):
        cand = "%s-%s.md" % ("-".join(tokens[:end]), suffix)
        if cand in listing:
            return cand, True
    return None, False


def _hashes(text):
    seen = []
    for m in _HASH.finditer(text):
        h = m.group(0)
        if any(ch.isdigit() for ch in h) and any(ch in "abcdef" for ch in h) and h not in seen:
            seen.append(h)
        if len(seen) >= _MAX_HASHES:
            break
    return seen


def git_commit_exists(repo, h):
    """Read-only: does ``h`` name a commit in ``repo``? (git cat-file -e)."""
    try:
        r = subprocess.run(["git", "-C", repo, "cat-file", "-e", h + "^{commit}"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _waiting_match(items, dept, name, engineer):
    pats = [re.compile(r"(?<![\w-])%s(?:\.md)?(?![\w-])" % re.escape(name), re.I)]
    if engineer:
        pats.append(re.compile(r"\bengineer\s+%s\b" % re.escape(engineer), re.I))
    for it in items:
        if getattr(it, "status", "open") != "open" or it.from_dept != dept:
            continue
        hay = "\n".join(filter(None, (it.id, it.session, it.body)))
        if any(p.search(hay) for p in pats):
            return it.id
    return None


# ---- the reader -------------------------------------------------------------

def read_board(agents_root, repos=(), live_sessions=(), waiting_items=(),
               commit_exists=git_commit_exists):
    """Build the board. Arguments:

    agents_root    folder holding ``<dept>/briefs`` and ``<dept>/notes`` (injectable)
    repos          repo paths used to confirm commit hashes named in reports (none: no
                   "Committed or pushed" column is ever filled)
    live_sessions  iterable of (engineer_id, brief_name) pairs; either may be None
    waiting_items  open WaitingItem objects (readers.waiting.read_waiting output)
    commit_exists  ``f(repo, hash) -> bool`` (default: read-only ``git cat-file -e``)
    """
    cards, problems = [], []
    live = [(str(e).lower() if e else None, str(b) if b else None) for e, b in live_sessions]
    try:
        depts = sorted(d for d in os.listdir(agents_root)
                       if os.path.isdir(os.path.join(agents_root, d, "briefs")))
    except OSError as e:
        return Board([], [(str(agents_root), "cannot list agents root: %s" % (e.strerror or e))])
    hash_cache = {}

    def known_commit(h):
        if h not in hash_cache:
            hash_cache[h] = any(commit_exists(r, h) for r in repos)
        return hash_cache[h]

    for dept in depts:
        briefs_dir = os.path.join(agents_root, dept, "briefs")
        notes_dir = os.path.join(agents_root, dept, "notes")
        try:
            files = sorted(n for n in os.listdir(briefs_dir) if n.endswith(".md"))
        except OSError as e:
            problems.append((briefs_dir, "cannot list briefs: %s" % (e.strerror or e)))
            continue
        try:
            listing = set(os.listdir(notes_dir))
        except OSError:
            listing = set()
        spawns = _read_spawns(notes_dir)
        dept_cards = []
        for fname in files:
            path = os.path.join(briefs_dir, fname)
            if not os.path.isfile(path):
                continue
            name = fname[:-3]
            tokens = _name_tokens(name)
            malformed, text = None, ""
            try:
                text = _read_text(path)
            except (OSError, UnicodeDecodeError) as e:
                malformed = "cannot read: %s" % e
            if malformed is None and is_reference_brief(fname, text):
                continue
            title, engineer = _title_and_engineer(text, name)
            if malformed is None and not text.strip():
                malformed = "empty brief"
            elif malformed is None and title is None:
                malformed = "no heading"
            if malformed:
                problems.append((path, malformed))
            engineer = engineer or _engineer_from_name(tokens)
            card = BriefCard(
                id="%s/%s" % (dept, name), name=name, title=title or name, department=dept,
                project=_project_from_tokens(tokens), model=parse_model(text),
                engineer=engineer, brief_path=path, malformed=malformed)
            card.updated_at = _mtime(path) or 0.0
            sp = spawns.get(fname)
            guessed = False
            # progress and report
            prog, g = _find_note(notes_dir, name, tokens, "progress", listing)
            if prog:
                card.progress_file = os.path.join(notes_dir, prog)
                card.progress_guessed = g
                guessed = guessed or g
            if sp and sp.get("report") and os.path.basename(str(sp["report"])) in listing:
                rep, g = os.path.basename(sp["report"]), False
            else:
                rep, g = _find_note(notes_dir, name, tokens, "report", listing)
            if rep:
                card.report_file = os.path.join(notes_dir, rep)
                card.report_guessed = g
                guessed = guessed or g
            pm = _mtime(card.progress_file) if card.progress_file else None
            rm = _mtime(card.report_file) if card.report_file else None
            card.updated_at = max(x for x in (card.updated_at, pm, rm) if x is not None)
            # times and model: spawn record is exact, else file times (guessed)
            if sp:
                card.started_at = sp["ts"]
                card.finished_at = sp["exit_ts"] or rm
                card.exit_code = sp["code"]
                card.model = card.model or sp.get("model")
                card.session = str(sp["child_id"]) if sp.get("child_id") is not None else None
                guessed = False
            if card.started_at is None and pm is not None:
                card.started_at, card.times_guessed = pm, True
            if card.finished_at is None and rm is not None:
                card.finished_at = rm
                card.times_guessed = card.times_guessed or not sp
            # live session
            live_hit = any((e and e == engineer) or (b and b in (name, fname)) for e, b in live)
            # waiting
            card.waiting_item = _waiting_match(waiting_items, dept, name, engineer)
            # commit
            if card.report_file and repos:
                try:
                    rtext = _read_text(card.report_file)
                except (OSError, UnicodeDecodeError):
                    rtext = ""
                for h in _hashes(rtext):
                    if known_commit(h):
                        card.commit = h
                        break
            # column
            if card.commit:
                card.column, why = COLUMNS[4], "report names commit %s" % card.commit[:12]
            elif card.report_file:
                card.column, why = COLUMNS[3], "report file exists"
            elif card.waiting_item:
                card.column, why = COLUMNS[2], "open waiting item %s" % card.waiting_item
            elif card.progress_file or live_hit:
                card.column = COLUMNS[1]
                why = "progress file exists" if card.progress_file else "live session matches"
            else:
                card.column, why = COLUMNS[0], "brief file only"
            card.reasons.append(why)
            if card.progress_guessed or card.report_guessed:
                card.reasons.append("files matched by name prefix")
            if card.column == COLUMNS[0] and not engineer and not (sp or card.waiting_item):
                guessed = True
                card.reasons.append("no engineer id: cannot place")
            if malformed:
                guessed = True
            card.placement_guessed = bool(guessed)
            dept_cards.append(card)
        # projects: a card with no engineer-id project takes the longest project of
        # its department that is a name prefix.
        known = sorted({c.project for c in dept_cards if c.project}, key=len, reverse=True)
        for c in dept_cards:
            if c.project is None:
                c.project = next((p for p in known if c.name.startswith(p + "-")), None)
        cards.extend(dept_cards)
    return Board(cards, problems)
