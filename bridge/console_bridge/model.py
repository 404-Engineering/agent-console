"""Data model for servers, workspaces and sessions (plan section 3).

Only the fields that come from herdr (plus last_output_at and the derived
flags) are filled here. ``department_id`` stays None until the mapping step.
Standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

HERDR_STATUSES = ("idle", "working", "blocked", "done", "unknown")


def _display_card(card: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    from .prompt_parse import display_card     # local import: prompt_parse is independent of model
    return display_card(card)


def _masked(text: Optional[str]) -> Optional[str]:
    """Secret-looking words hidden (SR1 F8): herdr titles can carry whatever a program set."""
    from .prompt_parse import mask_secrets     # local import, as above
    return mask_secrets(text)[0] if isinstance(text, str) else text


def _agent_session_value(raw: Any) -> Optional[str]:
    """herdr gives {source, agent, kind, value}; the app only needs the value."""
    if isinstance(raw, dict):
        value = raw.get("value")
        return str(value) if value is not None else None
    if isinstance(raw, str):
        return raw
    return None


@dataclass
class Server:
    id: str
    name: str = ""
    bridge_url: Optional[str] = None
    bridge_host: Optional[str] = None
    herdr_version: Optional[str] = None
    protocol: Optional[int] = None
    capabilities: Dict[str, Any] = field(default_factory=dict)
    reachable: bool = False
    last_seen: Optional[float] = None
    load_note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name or self.id,
            "bridge_url": self.bridge_url,
            "bridge_host": self.bridge_host,
            "herdr_version": self.herdr_version,
            "protocol": self.protocol,
            "capabilities": dict(self.capabilities),
            "reachable": self.reachable,
            "last_seen": self.last_seen,
            "load_note": self.load_note,
        }


@dataclass
class Workspace:
    server_id: str
    workspace_id: str
    label: str = ""
    number: Optional[int] = None
    herdr_status: str = "unknown"
    pane_count: int = 0
    tab_count: int = 0
    focused: bool = False
    department_id: Optional[str] = None

    @classmethod
    def from_herdr(cls, server_id: str, raw: Dict[str, Any]) -> "Workspace":
        return cls(
            server_id=server_id,
            workspace_id=raw["workspace_id"],
            label=raw.get("label", ""),
            number=raw.get("number"),
            herdr_status=raw.get("agent_status", "unknown"),
            pane_count=raw.get("pane_count", 0),
            tab_count=raw.get("tab_count", 0),
            focused=bool(raw.get("focused", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "server_id": self.server_id,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "number": self.number,
            "herdr_status": self.herdr_status,
            "pane_count": self.pane_count,
            "tab_count": self.tab_count,
            "focused": self.focused,
            "department_id": self.department_id,
        }


@dataclass
class Session:
    """One herdr pane. Key: (server_id, terminal_id)."""

    server_id: str
    terminal_id: str
    pane_id: str = ""
    tab_id: str = ""
    workspace_id: str = ""
    agent: Optional[str] = None
    name: Optional[str] = None
    terminal_title: Optional[str] = None
    cwd: Optional[str] = None
    foreground_cwd: Optional[str] = None
    herdr_status: str = "unknown"
    agent_session: Optional[str] = None
    state_change_seq: Optional[int] = None
    completion_seq: Optional[int] = None
    revision: int = 0
    last_output_at: Optional[float] = None
    prompt_card: Optional[Dict[str, Any]] = None
    suggestion_suspected: Optional[bool] = None
    last_sent: Optional[str] = None        # C1: secret-cut first line of the last send (audit log)
    last_sent_at: Optional[float] = None
    department_id: Optional[str] = None
    paused_banner: bool = False            # AP2: usage pause flag set and this is an agent session
    # Bookkeeping set by the store (not from herdr):
    exited: bool = False
    had_agent: bool = False
    gone_at: Optional[float] = None
    idle_question_shaped: bool = False   # detection buffer ends in question-shaped text
    # Filled by the caller that runs state.derive_state():
    state: Optional[str] = None
    may_be_waiting: bool = False
    duplicate: bool = False
    stale: bool = False
    stale_age_s: Optional[float] = None

    @property
    def key(self):
        return (self.server_id, self.terminal_id)

    @classmethod
    def from_herdr(cls, server_id: str, pane: Dict[str, Any],
                   agent: Optional[Dict[str, Any]] = None,
                   now: Optional[float] = None) -> "Session":
        """Build from a snapshot pane and, if present, its agent record.

        The agent record wins where both carry a field (it has the seq counters
        and the optional ``name``).
        """
        merged: Dict[str, Any] = dict(pane)
        if agent:
            merged.update({k: v for k, v in agent.items() if v is not None})
        agent_name = merged.get("agent")
        return cls(
            server_id=server_id,
            terminal_id=merged["terminal_id"],
            pane_id=merged.get("pane_id", ""),
            tab_id=merged.get("tab_id", ""),
            workspace_id=merged.get("workspace_id", ""),
            agent=agent_name,
            name=merged.get("name"),
            terminal_title=merged.get("terminal_title_stripped") or merged.get("terminal_title"),
            cwd=merged.get("cwd"),
            foreground_cwd=merged.get("foreground_cwd"),
            herdr_status=merged.get("agent_status", "unknown"),
            agent_session=_agent_session_value(merged.get("agent_session")),
            state_change_seq=merged.get("state_change_seq"),
            completion_seq=merged.get("completion_seq"),
            revision=int(merged.get("revision", 0) or 0),
            last_output_at=now,
            had_agent=bool(agent_name),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "server_id": self.server_id,
            "terminal_id": self.terminal_id,
            "pane_id": self.pane_id,
            "tab_id": self.tab_id,
            "workspace_id": self.workspace_id,
            "agent": self.agent,
            "name": self.name,
            "terminal_title": _masked(self.terminal_title),
            "cwd": self.cwd,
            "foreground_cwd": self.foreground_cwd,
            "herdr_status": self.herdr_status,
            "agent_session": self.agent_session,
            "state_change_seq": self.state_change_seq,
            "completion_seq": self.completion_seq,
            "revision": self.revision,
            "last_output_at": self.last_output_at,
            # shown masked (secret-looking words hidden); the stored card and hash stay raw
            "prompt_card": _display_card(self.prompt_card),
            "suggestion_suspected": self.suggestion_suspected,
            "last_sent": self.last_sent,
            "last_sent_at": self.last_sent_at,
            "department_id": self.department_id,
            "paused_banner": self.paused_banner,
            "state": self.state,
            "may_be_waiting": self.may_be_waiting,
            "idle_question_shaped": self.idle_question_shaped,
            "duplicate": self.duplicate,
            "stale": self.stale,
            "stale_age_s": self.stale_age_s,
        }


def sessions_to_dicts(sessions: List[Session]) -> List[Dict[str, Any]]:
    return [s.to_dict() for s in sessions]
