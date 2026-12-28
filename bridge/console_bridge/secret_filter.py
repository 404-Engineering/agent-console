"""The one shared secret-text filter (W1 wrote it, J1 had a copy; AP1 merged them here).

Used by the watcher's push text (alerts.py re-exports it), the journal, and anything else that
must not carry token-like text off the server. Standard library only.

Two strengths:
  * normal (default: journal pages, transcript search, API text): known token prefixes and
    shapes (Anthropic, VPN, GitLab, GitHub, Slack, AWS, Google, `sk-`, JWTs, Bearer
    tokens, `password=`-style values, credentials in URLs, broker API headers,
    private key headers), long plain alphanumeric runs, and
    very long mixed runs with `_` or `-`. Hyphenated slugs such as
    `agent-console-j1-journal-2026-12-18` are fine.
  * strict (push text): also any 32+ character run of letters, digits, `_` and `-`.
"""
import re
from typing import Callable, List, Optional, Sequence
from urllib.parse import unquote

MAX_PUSH_TEXT = 120

_COMMON = [
    # Private key headers: PEM, PGP ("PRIVATE KEY BLOCK") and OpenSSH.
    re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|OPENSSH)"),
    re.compile(r"sk-ant", re.I),
    re.compile(r"tskey", re.I),
    re.compile(r"glpat", re.I),
    re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{10,}"),   # GitHub tokens
    re.compile(r"\bxox[abprs]-"),                                   # Slack tokens
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}"),                    # AWS access key ids
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),                        # Google API keys
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),                         # sk- style API keys
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),   # JWTs
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),         # Authorization: Bearer
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"),  # user:password@ in a URL
    # `password=...`, `api_key: ...` and similar assignments with a value of 6+ characters,
    # also with a prefix such as `DB_PASSWORD=` or `aws_secret_access_key =`.
    re.compile(r"(?i)(?<![A-Za-z0-9])(?:password|passwd|pwd|passphrase|secret|api[_-]?key|access[_-]?key|"
               r"access[_-]?token|auth[_-]?token|refresh[_-]?token|client[_-]?secret|"
               r"private[_-]?key|secret[_-]?access[_-]?key)\b[\"']?\s*[:=]\s*[\"']?"
               r"[^\s\"']{6,}"),
    # Environment-style names with a long value: `GITLAB_TOKEN=...`, `SECRET_KEY = ...`.
    # Uppercase names only (case-sensitive), so code such as `token = response.json()` stays.
    re.compile(r"(?<![A-Za-z0-9_])[A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)[A-Z0-9_]*\s*=\s*\S{12,}"),
    re.compile(r"(?i)\bAPCA-API-(?:KEY-ID|SECRET-KEY)\b\s*[:=]?\s*\S{8,}"),   # broker API key headers
    # Broker key ids on their own: PK/AK + 18 uppercase letters and digits (SR1 F8).
    re.compile(r"(?<![A-Za-z0-9])[PA]K(?=[A-Z0-9]{0,17}\d)[A-Z0-9]{18}(?![A-Za-z0-9])"),
    # Plain `token` (any case, also `bot_token`, `id-token`, `"token":`) with a value that looks
    # like a credential: 12+ characters of token alphabet holding a letter and a digit, not
    # followed by `.`, `(` or `[`. So `token = response.json()`, `token = get_token()` and
    # `token = os.environ["X"]` stay visible (SR1 F8).
    re.compile(r"(?i)(?<![A-Za-z0-9])(?:[a-z0-9]+[_-])*token\b[\"']?\s*[:=]\s*[\"']?"
               r"(?=[A-Za-z0-9_\-+/=~]*\d)(?=[A-Za-z0-9_\-+/=~]*[A-Za-z])"
               r"[A-Za-z0-9_\-+/=~]{12,}(?![A-Za-z0-9_\-+/=~.(\[])"),
]
# Shape-only rules: any long run. These also hit hex digests and random ids (A1's `hash`,
# `prompt_hash`, `pending_id`), which `looks_secret_by_name` leaves out.
_LONG_RUNS = [
    re.compile(r"\b[A-Za-z0-9]{32,}\b"),         # long token-like string
    re.compile(r"[A-Za-z0-9+/]{40,}={0,2}"),       # long base64-like run
    re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{48,}\b"),
]
_KNOWN = list(_COMMON)
_COMMON = _KNOWN + _LONG_RUNS
_STRICT_ONLY = [
    re.compile(r"[A-Za-z0-9_\-]{32,}"),            # any long token-like run, slugs included
]


_PCT = re.compile(r"%[0-9A-Fa-f]{2}")


def _variants(text: str) -> List[str]:
    """The text, plus its percent-decoded forms (twice at most) when it holds `%XX` escapes,
    so `password%3Dhunter2xyz` and `api_key%22%3A%22...` are tested as decoded (SR1 F8)."""
    out = [text]
    cur = text
    for _ in range(2):
        if not _PCT.search(cur):
            break
        nxt = unquote(cur)
        if nxt == cur:
            break
        out.append(nxt)
        cur = nxt
    return out


def looks_secret(text: str, strict: bool = False) -> bool:
    if not text:
        return False
    pats = _COMMON + _STRICT_ONLY if strict else _COMMON
    return any(p.search(t) for t in _variants(str(text)) for p in pats)


def looks_secret_by_name(text: str) -> bool:
    """Only the known token prefixes and `name=value` rules, without the long-run shape rules."""
    if not text:
        return False
    return any(p.search(t) for t in _variants(str(text)) for p in _KNOWN)


def secret_line_flags(lines: Sequence[str], check: Optional[Callable[[str], bool]] = None
                      ) -> List[bool]:
    """Per line: does it look secret, on its own or joined with its neighbour?

    For transcripts (SR1 F8): a token wrapped across two lines (terminal width, base64 wrapped
    under 40 characters) falls below every length rule in each half. Each line is also tested
    joined with the next one (the first's trailing and the second's leading spaces removed):
      * neither line looks secret alone, the joined pair does: both are flagged;
      * one already looks secret: the other is flagged too only when its word at the seam
        looks like a token piece (8+ characters of token alphabet with a digit or a
        lower-then-upper letter pair) and a secret-looking match runs across the seam. So the
        second half of a wrapped key is hidden, while a normal line next to a key stays.
    `check` is the one-line test (default `looks_secret`); search passes its own name for it.
    """
    check = check or looks_secret
    lines = [l if isinstance(l, str) else str(l) for l in lines]
    alone = [bool(check(l)) for l in lines]
    flags = list(alone)
    for i in range(len(lines) - 1):
        a, b = lines[i].rstrip(), lines[i + 1].lstrip()
        if not a or not b or (alone[i] and alone[i + 1]):
            continue
        if not alone[i] and not alone[i + 1]:
            if check(a + b):
                flags[i] = flags[i + 1] = True
            continue
        left, right = a.split()[-1], b.split()[0]
        piece = right if alone[i] else left
        if _TOKEN_PIECE.match(piece) and _crosses_seam(left, right):
            flags[i] = flags[i + 1] = True
    return flags


_TOKEN_PIECE = re.compile(r"^(?=.*(?:\d|[a-z][A-Z]))[A-Za-z0-9_\-+/=~.]{8,}$")


def _crosses_seam(left: str, right: str) -> bool:
    """Does a secret-looking match start in `left` and end in `right` (`left + right`)?"""
    seam = len(left)
    for t in _variants(left + right):
        cut = seam if t == left + right else None
        for p in _COMMON:
            for m in p.finditer(t):
                if cut is None or (m.start() < cut < m.end()):
                    return True
    return False


def filter_secret_lines(markdown: str) -> str:
    """Drop every line that looks secret (normal strength)."""
    return "\n".join(l for l in markdown.split("\n") if not looks_secret(l))


def filter_push_text(text: Optional[str]) -> str:
    """Return a safe one-line push text: first line only, trimmed, or "" if it looks secret.

    The whole line is dropped (not redacted) when anything secret-looking is in it (strict).
    """
    if not text:
        return ""
    line = str(text).strip().splitlines()[0].strip() if str(text).strip() else ""
    if not line or looks_secret(line, strict=True):
        return ""
    if len(line) > MAX_PUSH_TEXT:
        line = line[:MAX_PUSH_TEXT - 1].rstrip() + "\u2026"
        if looks_secret(line, strict=True):
            return ""
    return line
