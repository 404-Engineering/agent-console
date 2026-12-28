"""Writes session-mixed.jsonl: one synthetic transcript with every kind of line the indexer must
handle. All secrets are fake. Run: python3 -I make_fixture.py <out-path>"""
import json
import sys

SID = "11111111-2222-3333-4444-555555555555"
CWD = "/home/example/agents/workshop"
FAKE_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE"


def line(kind, ts, **kw):
    d = {"type": kind, "sessionId": SID, "cwd": CWD, "timestamp": ts, "uuid": "u-" + ts}
    d.update(kw)
    return d


rows = [
    {"type": "session-owner", "sessionId": SID},
    {"type": "queue-operation", "operation": "enqueue", "content": "queued prompt zebraqueue"},
    line("user", "2026-12-10T10:00:00.000Z",
         message={"role": "user", "content": "Please look at the bridge alphaword today"}),
    line("assistant", "2026-12-10T10:00:05.000Z",
         message={"role": "assistant", "content": [
             {"type": "thinking", "thinking": "private thinking thinkword"},
             {"type": "text", "text": "I will read the bridge betaword file."},
             {"type": "tool_use", "id": "t1", "name": "Read",
              "input": {"file_path": "/etc/toolinputword"}}]}),
    line("user", "2026-12-10T10:00:06.000Z", toolUseResult={"stdout": "x"},
         message={"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t1",
              "content": "file says toolresultword " + FAKE_KEY}]}),
    line("user", "2026-12-10T10:00:07.000Z", isMeta=True,
         message={"role": "user", "content": "meta line metaword"}),
    line("user", "2026-12-10T10:00:08.000Z",
         message={"role": "user", "content":
                  "<system-reminder>reminderword hidden</system-reminder>real gammaword text"}),
    line("user", "2026-12-10T10:00:09.000Z",
         message={"role": "user", "content":
                  "<local-command-stdout>stdoutword</local-command-stdout>"}),
    line("assistant", "2026-12-10T10:00:10.000Z",
         message={"role": "assistant", "content": [
             {"type": "text", "text": "line one deltaword\nkey is " + FAKE_KEY + "\nline three"}]}),
    {"type": "attachment", "timestamp": "2026-12-10T10:00:11.000Z", "content": "attachword"},
    {"type": "system", "timestamp": "2026-12-10T10:00:12.000Z", "content": "systemword"},
    line("assistant", "2026-12-10T10:00:13.000Z", isApiErrorMessage=True,
         message={"role": "assistant", "content": [{"type": "text", "text": "apierrorword"}]}),
]

with open(sys.argv[1], "w", encoding="utf-8") as fh:
    for r in rows:
        fh.write(json.dumps(r) + "\n")
    fh.write("this line is not json notjsonword\n")
