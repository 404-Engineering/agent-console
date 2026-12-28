"""Push routing (plan section 6, decision 14.8).

Two notifiers behind one small interface:

* ``DryRunNotifier`` (the default) appends what it would send to a JSON-lines file.
* ``SshPushNotifier`` runs a configured SSH command to the push host with the title, priority and
  text as arguments. The push topic is never known here: it stays on the push host, behind the
  forced command of the Linux server's push key. Real ssh stays off until that key exists.

Config: ``~/.config/agent-console/notify.json`` (see ``examples/notify.example.json``)::

    {"mode": "dry-run"}
    {"mode": "ssh", "host": "push-host", "key_path": "~/.ssh/push_ed25519", "remote_command": "push-notify"}

A missing, unreadable or invalid file means dry-run (``NotifyConfig.problem`` says why).
Standard library only.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional

DEFAULT_CONFIG_PATH = "~/.config/agent-console/notify.json"
DEFAULT_DRYRUN_PATH = "~/.local/state/agent-console/notify-dryrun.jsonl"

DRY_RUN = "dry-run"
SSH = "ssh"
_KNOWN_KEYS = {"mode", "host", "key_path", "remote_command", "dry_run_path", "timeout_s"}
PRIORITIES = ("default", "urgent")


class Notifier:
    """send() returns True when the push was handed over, False when it was not."""

    def send(self, server: str, title: str, priority: str, text: str, now: Optional[float] = None) -> bool:
        raise NotImplementedError


class DryRunNotifier(Notifier):
    def __init__(self, path: str = DEFAULT_DRYRUN_PATH):
        self.path = os.path.expanduser(path)

    def send(self, server, title, priority, text, now=None):
        record = {"at": now, "server": server, "title": title, "priority": priority, "text": text}
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
            return True
        except OSError:
            return False


Runner = Callable[..., "subprocess.CompletedProcess"]


class SshPushNotifier(Notifier):
    """Runs ``ssh -i KEY HOST REMOTE_COMMAND --title T --priority P --server S -- TEXT``.

    ``runner`` is ``subprocess.run`` by default; tests pass a fake so no real ssh is ever run.
    """

    def __init__(self, host: str, key_path: str, remote_command: str,
                 runner: Optional[Runner] = None, timeout_s: float = 20.0):
        self.host = host
        self.key_path = os.path.expanduser(key_path)
        self.remote_command = remote_command
        self.timeout_s = timeout_s
        self._runner = runner or subprocess.run

    def build_argv(self, server: str, title: str, priority: str, text: str) -> List[str]:
        """The local ssh argv. The remote command line is one string, every argument quoted."""
        remote = " ".join([
            self.remote_command,
            "--title", shlex.quote(title),
            "--priority", shlex.quote(priority),
            "--server", shlex.quote(server),
            "--", shlex.quote(text),
        ])
        return ["ssh", "-i", self.key_path,
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes",
                self.host, remote]

    def send(self, server, title, priority, text, now=None):
        argv = self.build_argv(server, title, priority, text)
        try:
            result = self._runner(argv, capture_output=True, timeout=self.timeout_s, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return getattr(result, "returncode", 1) == 0


@dataclass(frozen=True)
class NotifyConfig:
    mode: str = DRY_RUN
    host: Optional[str] = None
    key_path: Optional[str] = None
    remote_command: Optional[str] = None
    dry_run_path: str = DEFAULT_DRYRUN_PATH
    timeout_s: float = 20.0
    problem: Optional[str] = None     # why we fell back to dry-run, if we did


def _fallback(problem: Optional[str]) -> NotifyConfig:
    return NotifyConfig(problem=problem)


def load_notify_config(path: str = DEFAULT_CONFIG_PATH) -> NotifyConfig:
    """Read notify.json. Never raises: anything wrong means dry-run."""
    path = os.path.expanduser(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return _fallback(None)
    except (OSError, ValueError) as e:
        return _fallback("notify config unreadable: %s" % e)
    if not isinstance(data, dict):
        return _fallback("notify config must hold an object")
    unknown = sorted(set(data) - _KNOWN_KEYS)
    if unknown:
        return _fallback("unknown notify config keys: %s" % ", ".join(unknown))
    mode = data.get("mode", DRY_RUN)
    dry_path = data.get("dry_run_path", DEFAULT_DRYRUN_PATH)
    if not isinstance(dry_path, str) or not dry_path:
        return _fallback("dry_run_path must be a non-empty string")
    if mode == DRY_RUN:
        return NotifyConfig(mode=DRY_RUN, dry_run_path=dry_path)
    if mode != SSH:
        return _fallback("mode must be 'dry-run' or 'ssh'")
    fields = {}
    for name in ("host", "key_path", "remote_command"):
        v = data.get(name)
        if not isinstance(v, str) or not v.strip():
            return _fallback("ssh mode needs %s" % name)
        fields[name] = v.strip()
    if fields["host"].startswith("-") or any(c.isspace() for c in fields["host"]):
        return _fallback("host looks wrong")
    timeout = data.get("timeout_s", 20.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return _fallback("timeout_s must be a positive number")
    return NotifyConfig(mode=SSH, dry_run_path=dry_path, timeout_s=float(timeout), **fields)


def make_notifier(config: NotifyConfig, runner: Optional[Runner] = None) -> Notifier:
    if config.mode == SSH:
        return SshPushNotifier(config.host, config.key_path, config.remote_command,
                               runner=runner, timeout_s=config.timeout_s)
    return DryRunNotifier(config.dry_run_path)
