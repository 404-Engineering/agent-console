"""Journal builder (plan section 3 "DigestDay", section 8 audit, screen 15; step J1).

One Markdown page per day, short enough to read aloud in about two minutes (under ~350
words). It is a summary of records and never carries pane contents, transcript text or the
text of anything sent through the app. Read-only on every source; the only write is the page
itself: `<journal_dir>/YYYY-MM-DD.md`, atomic, 0600, folder 0700.

Sources (every path is injectable; a missing one is simply an empty source):
  * audit lines          `<audit_dir>/YYYY-MM.jsonl` (B1): counts only (reads per device;
                         sent / approved / refused actions). Paths and texts are never copied.
  * job fire records     `<jobs_dir>/<label>.jsonl` (B4 readers.jobs); with optional `job_defs`
                         (readers.jobs.Job objects) late and missed fires are derived too.
  * briefs and reports   file mtimes under `<agents_root>/<dept>/briefs/*.md` and
                         `<dept>/notes/*-report.md`.
  * spawns               `<agents_root>/<dept>/notes/spawns.jsonl` (B2b).
  * alerts               `<alerts_path>` JSON, read through `read_alerts()` (see below).
  * waiting items        `<waiting_dir>/*.md` (B4 readers.waiting).

Public functions: build_day, build_today (for the 23:55 schedule), list_days, read_day,
filter_secret_lines.
"""
import datetime as _dt
import json
import os
import re
import tempfile
from zoneinfo import ZoneInfo

from . import alerts as _alerts
from . import spawns as _spawns
from .readers import jobs as _jobs
from .readers import waiting as _waiting

DEFAULT_TZ = "America/New_York"
DEFAULT_JOURNAL_DIR = os.path.expanduser("~/.local/state/agent-console/journal")
MAX_WORDS = 350
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SKIP_DEPTS = {"waiting"}

# ---------------------------------------------------------------- secret filter
# The one shared filter (secret_filter.py), normal strength: slugs like file names are fine.
from .secret_filter import filter_secret_lines, looks_secret  # noqa: E402,F401


def _tz(tz):
    return tz if isinstance(tz, _dt.tzinfo) else ZoneInfo(tz or DEFAULT_TZ)


def _as_date(d):
    if isinstance(d, _dt.datetime):
        return d.date()
    if isinstance(d, _dt.date):
        return d
    if isinstance(d, str) and _DATE_RE.match(d):
        return _dt.date.fromisoformat(d)
    raise ValueError("date must be YYYY-MM-DD")


def day_window(date, tz=DEFAULT_TZ):
    """(start, end) aware datetimes: local midnight to next local midnight (DST-safe)."""
    z = _tz(tz)
    d = _as_date(date)
    start = _dt.datetime.combine(d, _dt.time(0, 0), tzinfo=z)
    end = _dt.datetime.combine(d + _dt.timedelta(days=1), _dt.time(0, 0), tzinfo=z)
    # UTC, so that subtraction and comparison use real elapsed time (a DST day is 23 or 25 h)
    return start.astimezone(_dt.timezone.utc), end.astimezone(_dt.timezone.utc)


def _parse_time(value):
    """ISO text (Z, offset, or naive meaning UTC) -> aware datetime, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _dt.datetime.fromtimestamp(value, _dt.timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        t = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t


def _in(t, window):
    return t is not None and window[0] <= t < window[1]


def _clean_item(text, limit=60):
    """One short, single-line item; None if it looks secret or is empty."""
    raw = re.sub(r"\s+", " ", (text or "")).strip().strip("#").strip()
    if not raw or looks_secret(raw):
        return None
    # Aloud-friendly: drop "(...)" asides, even unclosed ones, and cut at a word boundary.
    text = re.sub(r"\s*\([^)]*(\)|$)", "", raw).strip(" ,;:-") or raw
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return text


def _title(path, fallback):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("#"):
                    return _clean_item(line) or _clean_item(fallback)
                if line:
                    break
    except OSError:
        pass
    return _clean_item(fallback)


def _plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def _listing(items, top, noun_plural=None):
    """'a, b, c and 4 more' (items already clean strings)."""
    items = [i for i in items if i]
    if top <= 0 or not items:
        return ""
    shown = items[:top]
    rest = len(items) - len(shown)
    text = ", ".join(shown)
    return text + (" and %d more" % rest if rest else "")


def _short_model(m):
    m = m or "unknown"
    m = m[len("claude-"):] if m.startswith("claude-") else m
    return m


# ---------------------------------------------------------------- readers
def _read_jsonl(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def read_audit_summary(audit_dir, window):
    """Counts only. {'reads': {device: n}, 'actions': {'sent':n,...}, 'refused_requests': n}."""
    out = {"reads": {}, "actions": {}, "approved": 0, "refused_requests": 0}
    if not audit_dir:
        return out
    months = set()
    for t in (window[0], window[1] - _dt.timedelta(seconds=1)):
        u = t.astimezone(_dt.timezone.utc)
        months.add(u.strftime("%Y-%m"))
    # the UTC month files around the window (a local day can straddle two)
    for m in sorted(months):
        for obj in _read_jsonl(os.path.join(audit_dir, m + ".jsonl")):
            t = _parse_time(obj.get("ts"))
            if not _in(t, window):
                continue
            action = obj.get("action")
            if isinstance(action, str) and action:
                result = obj.get("result") if isinstance(obj.get("result"), str) else "sent"
                out["actions"][result] = out["actions"].get(result, 0) + 1
                if "approv" in action.lower() and result == "sent":
                    out["approved"] += 1
                continue
            status = obj.get("status")
            if status in (403, 503):
                out["refused_requests"] += 1
                continue
            if obj.get("method") == "GET":
                dev = obj.get("device")
                dev = _clean_item(dev, 24) if isinstance(dev, str) else None
                dev = dev or "unknown device"
                out["reads"][dev] = out["reads"].get(dev, 0) + 1
    return out


def read_alerts(alerts_path):
    """Alerts from W1's alert state file, read through `alerts.AlertStore` (read-only).

    Returns [{'key': str, 'kind': str, 'subject': str, 'opened_at': dt|None, 'resolved_at': dt|None}].
    A missing or unreadable file gives [].
    """
    if not alerts_path:
        return []
    store = _alerts.AlertStore(alerts_path, quarantine=False)
    return [{"key": " ".join(a.key), "kind": a.kind, "subject": a.subject,
             "opened_at": _parse_time(a.opened_at), "resolved_at": _parse_time(a.resolved_at)}
            for a in store.all_alerts()]


def _read_waiting_all(folder):
    items = []
    if not folder:
        return items
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".md"))
    except OSError:
        return items
    for n in names:
        try:
            with open(os.path.join(folder, n), "r", encoding="utf-8") as f:
                items.append(_waiting.parse_item(f.read(), os.path.join(folder, n)))
        except (_waiting.WaitingParseError, OSError, UnicodeDecodeError):
            continue
    return items


def _item_time(dt, tz):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def _departments(agents_root):
    try:
        names = sorted(os.listdir(agents_root))
    except OSError:
        return []
    return [n for n in names
            if n not in _SKIP_DEPTS and not n.startswith(".")
            and os.path.isdir(os.path.join(agents_root, n))]


def _mtime(path):
    try:
        return _dt.datetime.fromtimestamp(os.stat(path).st_mtime, _dt.timezone.utc)
    except OSError:
        return None


def _dept_activity(agents_root, dept, window):
    briefs, reports, spawned = [], [], []
    root = os.path.join(agents_root, dept)
    for sub, suffix, bucket in (("briefs", ".md", briefs), ("notes", "-report.md", reports)):
        d = os.path.join(root, sub)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if not n.endswith(suffix):
                continue
            p = os.path.join(d, n)
            if _in(_mtime(p), window):
                bucket.append(_title(p, n[:-3]))
    sp = _spawns.load_spawns(os.path.join(root, "notes", "spawns.jsonl"), dept)
    for r in sp.records:
        if _in(_parse_time(r.ts), window):
            spawned.append(r)
    return briefs, reports, spawned


# ---------------------------------------------------------------- composing
def _compose(date, ctx, top, today_so_far):
    d = _as_date(date)
    lines = ["# Journal, %s (%s)%s" % (d.isoformat(), d.strftime("%A"),
                                       ", so far" if today_so_far else ""), ""]

    # --- departments
    lines.append("## What each department did")
    any_dept = False
    for dept, (briefs, reports, spawned) in ctx["depts"].items():
        if not (briefs or reports or spawned):
            continue
        any_dept = True
        parts = []
        if spawned:
            models = {}
            for r in spawned:
                m = _short_model(r.model)
                models[m] = models.get(m, 0) + 1
            fails = sum(1 for r in spawned if r.exited and r.exit_code not in (0, None))
            txt = "%s started (%s)" % (_plural(len(spawned), "engineer"),
                                       ", ".join("%s %d" % kv for kv in sorted(models.items())))
            if fails:
                txt += ", %d failed" % fails
            parts.append(txt)
        if briefs:
            parts.append("%s written" % _plural(len(briefs), "brief"))
        if reports:
            t = _listing(reports, top)
            parts.append("%s in%s" % (_plural(len(reports), "report"), (": " + t) if t else ""))
        lines.append("- **%s**: %s." % (dept, "; ".join(parts)))
    if not any_dept:
        lines.append("Nothing recorded.")
    lines.append("")

    # --- decisions
    lines.append("## Decisions made")
    answered = ctx["answered"]
    approved = ctx["audit"]["approved"]
    if answered or approved:
        if answered:
            t = _listing([_clean_item(i.body.split("\n", 1)[0]) for i in answered], top)
            lines.append("- %s answered%s." % (_plural(len(answered), "waiting item"),
                                               (": " + t) if t else ""))
        if approved:
            lines.append("- %s approved through the app." % _plural(approved, "prompt"))
    else:
        lines.append("None recorded.")
    lines.append("")

    # --- jobs
    lines.append("## Jobs")
    j = ctx["jobs"]
    if j["ok"] or j["failed"] or j["late"] or j["missed"]:
        bits = []
        if j["ok"]:
            bits.append("%d ran fine" % j["ok"])
        for k in ("late", "failed", "missed"):
            if j[k]:
                bits.append("%d %s" % (len(j[k]) if isinstance(j[k], list) else j[k], k))
        lines.append("- " + ", ".join(bits) + ".")
        names = sorted(set(j["late_names"] + j["failed_names"] + j["missed_names"]))
        t = _listing([_clean_item(n, 40) for n in names], top)
        if t:
            lines.append("- Check: %s." % t)
    else:
        lines.append("No job runs recorded.")
    lines.append("")

    # --- alerts
    lines.append("## Alerts")
    opened, resolved = ctx["alerts_opened"], ctx["alerts_resolved"]
    if opened or resolved:
        t = _listing([_clean_item(a["kind"].replace("_", " ") +
                                  (" " + a["subject"] if a.get("subject") else ""), 40)
                      for a in opened], top)
        lines.append("- %d opened%s, %d resolved." % (len(opened), (" (" + t + ")") if t else "",
                                                       len(resolved)))
    else:
        lines.append("None.")
    lines.append("")

    # --- activity through the app (counts only)
    a = ctx["audit"]
    lines.append("## Through the app")
    bits = []
    if a["reads"]:
        bits.append("reads: " + ", ".join("%s %d" % kv for kv in
                                          sorted(a["reads"].items(), key=lambda kv: -kv[1])[:max(top, 1)]))
    if a["actions"]:
        bits.append("actions: " + ", ".join("%d %s" % (n, k) for k, n in sorted(a["actions"].items())))
    if a["refused_requests"]:
        bits.append("%s refused" % _plural(a["refused_requests"], "request"))
    lines.append(("- " + "; ".join(bits) + ".") if bits else "Nothing recorded.")
    lines.append("")

    # --- still waiting
    lines.append("## Still waiting on you")
    w = ctx["still_open"]
    if w:
        t = _listing([_clean_item(i.body.split("\n", 1)[0], 70) for i in w], top)
        lines.append("- %s%s." % (_plural(len(w), "item"), (": " + t) if t else ""))
    else:
        lines.append("Nothing.")
    return "\n".join(lines).rstrip() + "\n"


def _word_count(text):
    return len(re.findall(r"\S+", text))


def _gather(date, tz, agents_root, audit_dir, jobs_dir, alerts_path, waiting_dir, job_defs, now):
    z = _tz(tz)
    window = day_window(date, z)
    ctx = {"depts": {}}
    if agents_root:
        for dept in _departments(agents_root):
            ctx["depts"][dept] = _dept_activity(agents_root, dept, window)
    ctx["audit"] = read_audit_summary(audit_dir, window)

    jobs = {"ok": 0, "failed": [], "late": [], "missed": [],
            "failed_names": [], "late_names": [], "missed_names": []}
    fires_by_label = {}
    if jobs_dir:
        try:
            files = sorted(n for n in os.listdir(jobs_dir) if n.endswith(".jsonl"))
        except OSError:
            files = []
        for n in files:
            label = n[:-len(".jsonl")]
            fires, _problems = _jobs.read_fire_records(os.path.join(jobs_dir, n))
            fires_by_label[label] = fires
            for f in fires:
                if not _in(f.when, window):
                    continue
                if f.skipped:
                    jobs["missed"].append(label)
                    jobs["missed_names"].append(label)
                elif f.ended_at is not None and f.exit_code not in (0, None):
                    jobs["failed"].append(label)
                    jobs["failed_names"].append(label)
                else:
                    jobs["ok"] += 1
    for job in job_defs or ():
        # Late and missed fires that the status rule derives (no record at all for a missed one).
        try:
            statuses = _jobs.fire_statuses(job, fires_by_label.get(job.label, []),
                                           min(now, window[1]), lookback=window[1] - window[0] +
                                           _dt.timedelta(hours=2))
        except Exception:
            continue
        for s in statuses:
            if not _in(s.expected_at, window):
                continue
            if s.status == "missed" and job.label not in jobs["missed"]:
                jobs["missed"].append(job.label)
                jobs["missed_names"].append(job.label)
            elif s.status == "late":
                jobs["late"].append(job.label)
                jobs["late_names"].append(job.label)
    ctx["jobs"] = jobs

    alerts = read_alerts(alerts_path)
    ctx["alerts_opened"] = [a for a in alerts if _in(a["opened_at"], window)]
    ctx["alerts_resolved"] = [a for a in alerts if _in(a["resolved_at"], window)]

    items = _read_waiting_all(waiting_dir)
    answered, still_open = [], []
    for i in items:
        if i.status == "answered" and _in(_item_time(_parse_time(i.answered_at), z), window):
            answered.append(i)
        if i.status == "open" and _item_time(i.created, z) < window[1]:
            still_open.append(i)
    ctx["answered"] = sorted(answered, key=lambda i: i.id)
    ctx["still_open"] = sorted(still_open, key=lambda i: i.id)
    return ctx


def render_day(date, *, tz=DEFAULT_TZ, agents_root=None, audit_dir=None, jobs_dir=None,
               alerts_path=None, waiting_dir=None, job_defs=None, now=None, max_words=MAX_WORDS):
    """Build the day's Markdown (no file written)."""
    z = _tz(tz)
    now = now or _dt.datetime.now(z)
    if now.tzinfo is None:
        now = now.replace(tzinfo=z)
    today_so_far = _as_date(date) == now.astimezone(z).date()
    ctx = _gather(date, z, agents_root, audit_dir, jobs_dir, alerts_path, waiting_dir,
                  job_defs, now)
    text = ""
    for top in (3, 2, 1, 0):
        text = filter_secret_lines(_compose(date, ctx, top, today_so_far))
        if _word_count(text) <= max_words:
            break
    return text


# ---------------------------------------------------------------- storage
def _page_path(journal_dir, date):
    return os.path.join(journal_dir, _as_date(date).isoformat() + ".md")


def _atomic_write(path, text):
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".journal-", suffix=".tmp", dir=d)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def build_day(date, *, journal_dir=DEFAULT_JOURNAL_DIR, force=False, tz=DEFAULT_TZ, now=None,
              **sources):
    """Build and store one day's page; return its Markdown.

    Today (in `tz`) always rebuilds, so on-demand calls stay fresh until 23:59. A past day that
    already has a page is returned as stored unless `force=True`. `sources` are the keyword
    arguments of render_day (agents_root, audit_dir, jobs_dir, alerts_path, waiting_dir, job_defs).
    """
    z = _tz(tz)
    now = now or _dt.datetime.now(z)
    is_today = _as_date(date) == now.astimezone(z).date()
    path = _page_path(journal_dir, date)
    if not is_today and not force:
        existing = read_day(date, journal_dir)
        if existing is not None:
            return existing
    text = render_day(date, tz=z, now=now, **sources)
    _atomic_write(path, text)
    return text


def build_today(*, tz=DEFAULT_TZ, now=None, **kwargs):
    """For the 23:55 schedule: rebuild today's page."""
    z = _tz(tz)
    now = now or _dt.datetime.now(z)
    return build_day(now.astimezone(z).date(), tz=z, now=now, **kwargs)


def list_days(journal_dir=DEFAULT_JOURNAL_DIR):
    """Dates that have a page, newest first, as 'YYYY-MM-DD'."""
    try:
        names = os.listdir(journal_dir)
    except OSError:
        return []
    days = [n[:-3] for n in names if n.endswith(".md") and _DATE_RE.match(n[:-3])]
    return sorted(days, reverse=True)


def read_day(date, journal_dir=DEFAULT_JOURNAL_DIR):
    """The stored page, or None. A malformed date raises ValueError (no path tricks)."""
    try:
        with open(_page_path(journal_dir, date), "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None
