"""Waiting-item reader (plan section 3, WaitingItem; decision 14.3).

Reads `<folder>/*.md` (the folder is `agents/waiting/`, injectable). Each file is

    ---
    id: 2026-12-16-workshop-001
    status: open            # open | answered | withdrawn
    kind: decision          # question | decision | approval | fyi
    from: workshop
    session: mac/term_...   # optional
    created: 2026-12-16T14:05
    options: [A, B]         # optional
    recommended: A          # optional; must be one of options, else ignored and reported
    answer:                 # empty value allowed
    answered_at:
    answered_by:
    ---
    Body text.

Front matter grammar (strict): one `key: value` per line; blank lines and whole-line
`# comments` are skipped; ` # comment` after a value is stripped; a value is plain text,
empty, or a flat `[a, b]` list; keys are lowercase `[a-z_][a-z0-9_]*` and may not repeat.
Unknown keys are kept in `extra`. Anything else makes the file malformed: it is skipped
and reported, never raised. Read-only.
"""
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

STATUSES = ("open", "answered", "withdrawn")
KINDS = ("question", "decision", "approval", "fyi")
_KEY_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_KNOWN = {"id", "status", "kind", "from", "session", "created", "options", "recommended",
          "answer", "answered_at", "answered_by"}
RECOMMENDED_PROBLEM = "recommended is not one of the options"


class WaitingParseError(ValueError):
    pass


@dataclass(frozen=True)
class WaitingItem:
    id: str
    status: str
    kind: str
    from_dept: str
    created: datetime
    body: str
    session: Optional[str] = None
    options: Optional[tuple] = None
    answer: Optional[str] = None
    answered_at: Optional[str] = None
    answered_by: Optional[str] = None
    path: Optional[str] = None
    extra: dict = field(default_factory=dict)
    recommended: Optional[str] = None
    problems: tuple = ()      # non-fatal notes: the item loaded, but something was ignored


def _strip_comment(value):
    m = re.search(r"\s#", value)
    return value[:m.start()] if m else value


def _value(raw):
    v = _strip_comment(raw).strip()
    if v.startswith("["):
        if not v.endswith("]"):
            raise WaitingParseError("unterminated list: %r" % raw)
        inner = v[1:-1].strip()
        if not inner:
            return []
        items = [p.strip() for p in inner.split(",")]
        if any(not p or "[" in p or "]" in p for p in items):
            raise WaitingParseError("bad list: %r" % raw)
        return [_unquote(p) for p in items]
    return _unquote(v)


def _unquote(v):
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def parse_front_matter(text):
    """Return (dict, body). Raises WaitingParseError for anything off-shape."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise WaitingParseError("file must start with '---'")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise WaitingParseError("front matter is not closed with '---'") from None
    meta = {}
    for n, line in enumerate(lines[1:end], start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t":
            raise WaitingParseError("line %d: indented line" % n)
        key, sep, rest = line.partition(":")
        if not sep or not _KEY_RE.match(key):
            raise WaitingParseError("line %d: expected 'key: value'" % n)
        if key in meta:
            raise WaitingParseError("line %d: duplicate key %r" % (n, key))
        meta[key] = _value(rest)
    body = "\n".join(lines[end + 1:]).strip("\n")
    return meta, body


def parse_item(text, path=None):
    meta, body = parse_front_matter(text)
    for key in ("id", "status", "kind", "from", "created"):
        if not meta.get(key) or not isinstance(meta[key], str):
            raise WaitingParseError("missing or empty %r" % key)
    if meta["status"] not in STATUSES:
        raise WaitingParseError("status %r not in %s" % (meta["status"], "|".join(STATUSES)))
    if meta["kind"] not in KINDS:
        raise WaitingParseError("kind %r not in %s" % (meta["kind"], "|".join(KINDS)))
    try:
        created = datetime.fromisoformat(meta["created"])
    except ValueError:
        raise WaitingParseError("created %r is not an ISO date-time" % meta["created"]) from None
    options = meta.get("options")
    if options is not None and not isinstance(options, list):
        raise WaitingParseError("options must be a [a, b] list")
    for key in ("session", "answer", "answered_at", "answered_by", "recommended"):
        if isinstance(meta.get(key), list):
            raise WaitingParseError("%r must not be a list" % key)
    recommended, notes = None, ()
    if meta.get("recommended"):
        if options and meta["recommended"] in options:
            recommended = meta["recommended"]
        else:
            notes = (RECOMMENDED_PROBLEM,)
    return WaitingItem(
        id=meta["id"], status=meta["status"], kind=meta["kind"], from_dept=meta["from"],
        created=created, body=body, session=meta.get("session") or None,
        options=tuple(options) if options else None, answer=meta.get("answer") or None,
        answered_at=meta.get("answered_at") or None, answered_by=meta.get("answered_by") or None,
        path=path, extra={k: v for k, v in meta.items() if k not in _KNOWN},
        recommended=recommended, problems=notes,
    )


def _sort_key(item):
    # Naive and aware datetimes can't be compared; compare on the naive wall-clock part.
    return (item.created.replace(tzinfo=None), item.id)


def read_waiting(folder):
    """Return (open_items newest first, problems). problems = [(filename, reason)].

    A missing folder is not an error: it yields ([], []).
    """
    items, problems = [], []
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".md"))
    except FileNotFoundError:
        return [], []
    except OSError as e:
        return [], [(str(folder), "cannot list folder: %s" % (e.strerror or e))]
    for name in names:
        path = os.path.join(folder, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            items.append(parse_item(text, path))
        except WaitingParseError as e:
            problems.append((name, str(e)))
        except (OSError, UnicodeDecodeError) as e:
            problems.append((name, "cannot read: %s" % e))
    seen = set()
    open_items = []
    for it in sorted(items, key=_sort_key, reverse=True):
        if it.status != "open":
            continue
        if it.id in seen:
            problems.append((os.path.basename(it.path), "duplicate id %r" % it.id))
            continue
        seen.add(it.id)
        open_items.append(it)
        for note in it.problems:
            problems.append((os.path.basename(it.path), note))
    return open_items, problems
