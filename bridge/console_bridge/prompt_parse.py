"""Parse the screen text of a blocked pane (plan section 4, "Approving permission prompts").

Input is the text from ``pane.read`` (``source=detection`` is best). Output is a
prompt card: kind (permission or question), title, the text shown, the numbered
options, and a SHA-256 hash of the normalised prompt text. The hash ignores
which option is highlighted, so moving the cursor does not change it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

PERMISSION = "permission"
QUESTION = "question"

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_OPTION = re.compile(r"^\s*(?P<mark>[❯>›→▶●○]\s*)?(?P<num>\d{1,2})[.)]\s+(?P<label>\S.*?)\s*$")
_RULE = re.compile(r"^\s*[─━═╌╍┄┅\-_]{6,}\s*$")
_BOX_TOP = re.compile(r"^\s*[╭┌╔]")
_BOX_EDGE = re.compile(r"^\s*[│┃║]\s?(?P<body>.*?)\s*[│┃║]?\s*$")
_BOX_BOTTOM = re.compile(r"^\s*[╰└╚]")
_HINT = re.compile(r"(esc to cancel|enter to select|↑/↓ to navigate|tab to amend|to navigate|esc to interrupt)",
                   re.IGNORECASE)
_INPUT_LINE = re.compile(r"^\s*(?:[❯>›]\s?.*|\?\s+for shortcuts.*)$")
_STATUS_LINE = re.compile(r"(⏵⏵|bypass permissions|auto-accept|shift\+tab to cycle|\? for shortcuts|"
                          r"ctrl\+[a-z] to |esc to interrupt|tokens\)|\d+% context)", re.IGNORECASE)
_YESNO = re.compile(r"(\(y/n\)|\[y/n\]|\(yes/no\)|\[yes/no\]|\(y/N\)|\[Y/n\])", re.IGNORECASE)
_PROMPT_HEADLINE = re.compile(r"^\s*(do you want|would you like|allow|proceed|approve|trust)\b.*\?\s*$",
                              re.IGNORECASE)


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _lines(text: str) -> List[str]:
    return [ln.rstrip() for ln in strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def _unbox(line: str) -> str:
    m = _BOX_EDGE.match(line)
    return m.group("body") if m else line


@dataclass
class PromptCard:
    kind: str                       # PERMISSION or QUESTION
    title: str
    text: str                       # the prompt text as shown (cleaned of ANSI)
    options: List[Dict[str, Any]] = field(default_factory=list)
    prompt_hash: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "title": self.title,
            "text": self.text,
            "options": [dict(o) for o in self.options],
            "prompt_hash": self.prompt_hash,
        }


def normalise_for_hash(text: str) -> str:
    """Whitespace-collapsed text without the selection marker and blank lines."""
    out = []
    for ln in _lines(text):
        ln = _unbox(ln)
        ln = re.sub(r"^\s*[❯>›→▶]\s*(?=\d)", "", ln)       # highlight moves between options
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln and not _RULE.match(ln):
            out.append(ln)
    return "\n".join(out)


def prompt_hash(text: str) -> str:
    return hashlib.sha256(normalise_for_hash(text).encode("utf-8")).hexdigest()


def _find_options(lines: List[str]):
    """Return (first_idx, last_idx, options) of the last numbered list starting at 1."""
    matches = []
    for i, ln in enumerate(lines):
        m = _OPTION.match(_unbox(ln))
        if m:
            matches.append((i, m))
    start = None
    for j in range(len(matches) - 1, -1, -1):
        if int(matches[j][1].group("num")) == 1:
            start = j
            break
    if start is None:
        return None
    run = [matches[start]]
    for i, m in matches[start + 1:]:
        # options must be consecutive numbers with only a few description lines between
        if int(m.group("num")) == int(run[-1][1].group("num")) + 1 and i - run[-1][0] <= 6:
            run.append((i, m))
        else:
            break
    options = []
    for i, m in run:
        options.append({
            "key": m.group("num"),
            "label": m.group("label"),
            "selected": bool(m.group("mark") and m.group("mark").strip() in "❯>›→▶"),
        })
    return run[0][0], run[-1][0], options


def _block_start(lines: List[str], first_opt: int) -> int:
    """Walk up from the first option to the top of the prompt block."""
    i = first_opt
    blank_run = 0
    steps = 0
    while i > 0 and steps < 30:
        prev = lines[i - 1]
        if _RULE.match(prev) or _BOX_TOP.match(prev):
            break
        if not prev.strip():
            blank_run += 1
            if blank_run >= 3:
                break
        else:
            blank_run = 0
        i -= 1
        steps += 1
    # skip leading blanks
    while i < first_opt and not lines[i].strip():
        i += 1
    return i


def _block_end(lines: List[str], last_opt: int) -> int:
    """Include description lines after the last option and the key-hint line."""
    end = last_opt
    for i in range(last_opt + 1, min(len(lines), last_opt + 8)):
        ln = _unbox(lines[i])
        if _RULE.match(lines[i]) or _BOX_BOTTOM.match(lines[i]):
            break
        if not ln.strip():
            continue
        if _HINT.search(ln) or ln.startswith(" ") or ln.startswith("\t"):
            end = i
        else:
            break
    return end


def parse_prompt(screen_text: str) -> Optional[PromptCard]:
    """Return a PromptCard if the screen shows a numbered prompt, else None.

    permission: Claude Code's tool approval (options start with Yes ... No).
    question: any other numbered menu (for example AskUserQuestion), or an
    unnumbered yes/no question on the last line.
    """
    lines = _lines(screen_text)
    found = _find_options(lines)
    if found is None:
        # Unnumbered "(y/n)" style question: treat as a question without options.
        meaningful = [ln for ln in lines if ln.strip() and not _RULE.match(ln)]
        if meaningful and _YESNO.search(meaningful[-1]):
            text = "\n".join(_unbox(ln).strip() for ln in meaningful[-6:])
            return PromptCard(QUESTION, meaningful[-1].strip(), text, [], prompt_hash(text))
        return None
    first, last, options = found
    start = _block_start(lines, first)
    end = _block_end(lines, last)
    block = [_unbox(ln) for ln in lines[start:end + 1]]
    # Drop trailing/leading blank lines but keep inner layout.
    while block and not block[-1].strip():
        block.pop()
    text = "\n".join(ln.rstrip() for ln in block).strip("\n")

    labels = [o["label"].lower() for o in options]
    has_yes = any(re.match(r"yes\b", lab) for lab in labels)
    has_no = any(re.match(r"no\b", lab) for lab in labels)
    kind = PERMISSION if (has_yes and has_no) else QUESTION

    header_lines = [_unbox(ln).strip() for ln in lines[start:first] if _unbox(ln).strip()]
    title = ""
    if header_lines:
        # Permission dialogs lead with a tool title ("Bash command", "Edit file");
        # questions lead with their header chip or the question itself.
        title = header_lines[0]
        title = re.sub(r"^[☐☒✔□■]\s*", "", title)
    if not title:
        title = options[0]["label"]
    return PromptCard(kind, title, text, options, prompt_hash(text))


HIDDEN = "[hidden]"


def mask_secrets(text: Optional[str]):
    """Return (masked text, secret_suspected) using the shared secret filter (normal strength).

    Each whitespace-separated word that looks secret becomes ``[hidden]``; a line that looks
    secret only as a whole (e.g. a private key header) is hidden entirely. Layout is kept.
    """
    from .secret_filter import looks_secret
    if not text:
        return text, False
    out, suspected = [], False
    for line in str(text).split("\n"):
        if not looks_secret(line):
            out.append(line)
            continue
        suspected = True
        parts = re.split(r"(\s+)", line)
        masked = [HIDDEN if (p and not p.isspace() and looks_secret(p)) else p for p in parts]
        line2 = "".join(masked)
        out.append(line2 if not looks_secret(line2) else HIDDEN)
    return "\n".join(out), suspected


def display_card(card: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The prompt card as shown to apps: secret-looking text masked, `secret_suspected` set.

    `prompt_hash` is left as computed on the raw screen text, so approving still works.
    """
    if not card:
        return card
    out = dict(card)
    suspected = False
    for key in ("text", "title"):
        if isinstance(out.get(key), str):
            out[key], hit = mask_secrets(out[key])
            suspected = suspected or hit
    opts = []
    for o in out.get("options") or []:
        o = dict(o)
        if isinstance(o.get("label"), str):
            o["label"], hit = mask_secrets(o["label"])
            suspected = suspected or hit
        opts.append(o)
    out["options"] = opts
    out["secret_suspected"] = suspected
    return out


def classify(screen_text: str) -> Optional[str]:
    """PERMISSION, QUESTION or None (the screen could not be parsed)."""
    card = parse_prompt(screen_text)
    return card.kind if card else None


def ends_in_question(screen_text: str) -> bool:
    """Heuristic for an idle pane: does the last real output line ask something?

    Ignores Claude Code's input box, rules and status line. True when the last
    meaningful line ends in "?" (allowing a closing quote or bracket), or carries
    a (y/n)-style marker, or a numbered menu is showing.
    """
    lines = _lines(screen_text)
    meaningful: List[str] = []
    for ln in lines:
        body = _unbox(ln)
        if not body.strip() or _RULE.match(ln) or _BOX_TOP.match(ln) or _BOX_BOTTOM.match(ln):
            continue
        if _INPUT_LINE.match(body) and not _OPTION.match(body):
            continue
        if _STATUS_LINE.search(body):
            continue
        meaningful.append(body.strip())
    if not meaningful:
        return False
    last = meaningful[-1]
    if _YESNO.search(last):
        return True
    if re.search(r"\?[\s\"'”’)\]*_`]*$", last):
        return True
    if _find_options(lines) is not None and any(_HINT.search(ln) for ln in lines[-8:]):
        return True
    return False
