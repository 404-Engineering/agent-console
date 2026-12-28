import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge import transcripts as tr

PROMPT = "You are engineer T1. Read briefs/ex-common.md and briefs/ex-thing.md. SECRET-PROMPT-TEXT"


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


def engineer_rows(sid, start="2026-12-18T10:00:00.000Z", end="2026-12-18T10:20:00.000Z", cwd="/w/agents/eng"):
    return [
        {"type": "session-owner", "accountUuid": "ACCOUNT-SECRET", "sessionId": sid},
        {"type": "queue-operation", "operation": "enqueue", "timestamp": start, "sessionId": sid,
         "content": PROMPT},
        {"type": "user", "isSidechain": False, "timestamp": start, "entrypoint": "sdk-cli", "cwd": cwd,
         "sessionId": sid, "message": {"role": "user", "content": PROMPT}},
        {"type": "assistant", "timestamp": "2026-12-18T10:10:00.000Z", "sessionId": sid,
         "message": {"content": [{"type": "text", "text": "SECRET-MESSAGE-TEXT"}]}},
        {"type": "assistant", "timestamp": end, "sessionId": sid,
         "message": {"content": [{"type": "text", "text": "SECRET-MESSAGE-TEXT"}]}},
    ]


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.proj = os.path.join(self.root, "-w-agents-eng")

    def test_engineer_session(self):
        write_jsonl(os.path.join(self.proj, "s1.jsonl"), engineer_rows("s1"))
        (m,) = tr.TranscriptIndex(self.root).scan()
        self.assertEqual((m.session_id, m.cwd, m.entrypoint), ("s1", "/w/agents/eng", "sdk-cli"))
        self.assertTrue(m.is_print)
        self.assertEqual((m.engineer_id, m.brief), ("T1", "ex-thing"))
        self.assertEqual(m.first_ts, 1797588000.0)
        self.assertEqual(m.last_ts, 1797589200.0)

    def test_interactive_session_has_no_engineer(self):
        rows = [{"type": "user", "timestamp": "2026-12-18T09:00:00Z", "entrypoint": "cli", "cwd": "/w",
                 "message": {"content": [{"type": "text", "text": "Read CLAUDE.md"}]}},
                {"type": "assistant", "timestamp": "2026-12-18T09:05:00Z"}]
        write_jsonl(os.path.join(self.proj, "pm.jsonl"), rows)
        (m,) = tr.TranscriptIndex(self.root).scan()
        self.assertFalse(m.is_print)
        self.assertEqual((m.engineer_id, m.brief), (None, None))

    def test_no_text_or_account_in_result(self):
        write_jsonl(os.path.join(self.proj, "s1.jsonl"), engineer_rows("s1"))
        text = repr(tr.TranscriptIndex(self.root).scan())
        for bad in ("SECRET-PROMPT-TEXT", "SECRET-MESSAGE-TEXT", "ACCOUNT-SECRET"):
            self.assertNotIn(bad, text)

    def test_subagents(self):
        write_jsonl(os.path.join(self.proj, "s1.jsonl"), engineer_rows("s1"))
        sub = os.path.join(self.proj, "s1", "subagents", "agent-abc123.jsonl")
        write_jsonl(sub, [{"isSidechain": True, "agentId": "abc123", "sessionId": "s1",
                           "timestamp": "2026-12-18T10:02:00Z"},
                          {"isSidechain": True, "agentId": "abc123", "sessionId": "s1",
                           "timestamp": "2026-12-18T10:04:00Z"}])
        (m,) = tr.TranscriptIndex(self.root).scan()
        (s,) = m.subagents
        self.assertEqual((s.agent_id, s.parent_session_id), ("abc123", "s1"))
        self.assertEqual((s.first_ts, s.last_ts), (1797588120.0, 1797588240.0))

    def test_long_last_line_still_found(self):
        rows = engineer_rows("s1")
        rows[-1]["pad"] = "x" * (tr.TAIL_START * 2)
        write_jsonl(os.path.join(self.proj, "s1.jsonl"), rows)
        (m,) = tr.TranscriptIndex(self.root).scan()
        self.assertEqual(m.last_ts, 1797589200.0)

    def test_garbage_lines_and_empty_file(self):
        write_jsonl(os.path.join(self.proj, "bad.jsonl"), ["{not json", "[]"])
        write_jsonl(os.path.join(self.proj, "empty.jsonl"), [])
        metas = tr.TranscriptIndex(self.root).scan()
        self.assertEqual(sorted(m.session_id for m in metas), ["bad", "empty"])
        self.assertTrue(all(m.last_ts is None for m in metas))

    def test_cache_by_size_and_mtime(self):
        path = os.path.join(self.proj, "s1.jsonl")
        write_jsonl(path, engineer_rows("s1"))
        idx = tr.TranscriptIndex(self.root)
        idx.scan()
        idx.scan()
        self.assertEqual(idx.read_count, 1)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-12-18T11:00:00Z"}) + "\n")
        (m,) = idx.scan()
        self.assertEqual(idx.read_count, 2)
        self.assertEqual(m.last_ts, 1797591600.0)

    def test_modified_after_skips_old_files(self):
        path = os.path.join(self.proj, "old.jsonl")
        write_jsonl(path, engineer_rows("old"))
        os.utime(path, (1000, 1000))
        idx = tr.TranscriptIndex(self.root)
        self.assertEqual(idx.scan(modified_after=2000), [])
        self.assertEqual(idx.read_count, 0)
        self.assertEqual(len(idx.scan()), 1)

    def test_missing_root(self):
        self.assertEqual(tr.TranscriptIndex(os.path.join(self.root, "nope")).scan(), [])


if __name__ == "__main__":
    unittest.main()
