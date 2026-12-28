import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import datetime
import json
import os
import stat
import tempfile
import threading
import unittest

from console_bridge.audit import AuditError, AuditLog, append


def at(y, m, d, hh=0, mm=0, ss=0):
    return lambda: datetime.datetime(y, m, d, hh, mm, ss, tzinfo=datetime.timezone.utc)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "audit")

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return [json.loads(line) for line in f]

    def test_line_and_modes(self):
        log = AuditLog(self.dir, now=at(2026, 12, 18, 9, 30, 5))
        rec = log.append({"peer": "100.100.100.2", "method": "GET", "path": "/health",
                          "status": 200, "reason": None})
        self.assertEqual(rec["ts"], "2026-12-18T09:30:05Z")
        lines = self.read("2026-12.jsonl")
        self.assertEqual(lines, [rec])
        path = os.path.join(self.dir, "2026-12.jsonl")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)

    def test_month_rotation_utc(self):
        AuditLog(self.dir, now=at(2026, 12, 31, 23, 59, 59)).append({"n": 1})
        AuditLog(self.dir, now=at(2027, 1, 1, 0, 0, 0)).append({"n": 2})
        self.assertEqual(self.read("2026-12.jsonl")[0]["n"], 1)
        self.assertEqual(self.read("2027-01.jsonl")[0]["n"], 2)

    def test_append_only_and_open_schema(self):
        log = AuditLog(self.dir, now=at(2026, 12, 18))
        log.append({"a": 1})
        log.append({"action": "send_text", "terminal_id": "t1", "tier": 1, "ts": "given"})
        lines = self.read("2026-12.jsonl")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["ts"], "given")
        self.assertEqual(lines[1]["tier"], 1)

    def test_newlines_stay_on_one_line(self):
        log = AuditLog(self.dir, now=at(2026, 12, 18))
        log.append({"text": "line1\nline2"})
        with open(os.path.join(self.dir, "2026-12.jsonl")) as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_loose_existing_file_tightened(self):
        os.makedirs(self.dir, mode=0o700)
        path = os.path.join(self.dir, "2026-12.jsonl")
        with open(path, "w"):
            pass
        os.chmod(path, 0o664)
        AuditLog(self.dir, now=at(2026, 12, 18)).append({"a": 1})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_threads(self):
        log = AuditLog(self.dir, now=at(2026, 12, 18))
        def work(i):
            for j in range(50):
                log.append({"i": i, "j": j, "pad": "x" * 500})
        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = self.read("2026-12.jsonl")
        self.assertEqual(len(lines), 400)

    def test_write_failure_raises(self):
        blocker = os.path.join(self.tmp.name, "file")
        with open(blocker, "w"):
            pass
        with self.assertRaises(AuditError):
            AuditLog(os.path.join(blocker, "audit")).append({"a": 1})
        with self.assertRaises(AuditError):
            AuditLog(self.dir).append(["not", "a", "dict"])
        with self.assertRaises(AuditError):
            AuditLog(self.dir).append({"bad": Unserialisable()})

    def test_module_append_with_dir(self):
        append({"a": 1}, audit_dir=self.dir)
        self.assertEqual(len(os.listdir(self.dir)), 1)


class Unserialisable:
    def __str__(self):
        raise ValueError("no")


if __name__ == "__main__":
    unittest.main()
