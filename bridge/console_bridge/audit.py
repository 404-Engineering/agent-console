"""Append-only audit log: <audit_dir>/YYYY-MM.jsonl (UTC month), one JSON object per line.

File mode 0600, folder 0700. Thread-safe: one lock, one os.write per line, O_APPEND.
The record schema is open: later steps (C1 control, A1 audit view) add their own keys.
Callers decide what a write failure means; the server refuses everything except /health.
"""
import datetime
import json
import os
import threading

DEFAULT_AUDIT_DIR = os.path.expanduser("~/.local/state/agent-console/audit")


class AuditError(OSError):
    """The audit line could not be written."""


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _ensure_private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o700)


class AuditLog:
    def __init__(self, audit_dir=DEFAULT_AUDIT_DIR, now=_utcnow):
        self.audit_dir = audit_dir
        self._now = now
        self._lock = threading.Lock()

    def path_for(self, when):
        return os.path.join(self.audit_dir, when.strftime("%Y-%m") + ".jsonl")

    def append(self, record):
        """Write one line. Adds `ts` (UTC, ISO 8601, Z) if missing. Raises AuditError.

        Returns the record as written (a copy, with ts).
        """
        if not isinstance(record, dict):
            raise AuditError("audit record must be a dict")
        when = self._now()
        rec = dict(record)
        rec.setdefault("ts", when.strftime("%Y-%m-%dT%H:%M:%SZ"))
        try:
            line = (json.dumps(rec, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        except (TypeError, ValueError) as e:
            raise AuditError(f"audit record not serialisable: {e}")
        with self._lock:
            try:
                _ensure_private_dir(self.audit_dir)
                fd = os.open(self.path_for(when),
                             os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
                try:
                    if os.fstat(fd).st_mode & 0o077:
                        os.fchmod(fd, 0o600)
                    written = os.write(fd, line)
                    if written != len(line):
                        raise AuditError("short write to audit log")
                finally:
                    os.close(fd)
            except AuditError:
                raise
            except OSError as e:
                raise AuditError(f"cannot write audit log: {e.strerror or e}")
        return rec


_default = None
_default_lock = threading.Lock()


def append(record, audit_dir=None):
    """Module-level helper: append to the default log (or to `audit_dir`)."""
    global _default
    if audit_dir is not None:
        return AuditLog(audit_dir).append(record)
    with _default_lock:
        if _default is None:
            _default = AuditLog()
    return _default.append(record)
