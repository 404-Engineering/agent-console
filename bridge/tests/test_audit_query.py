import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import shutil
import tempfile
import unittest

from console_bridge import audit_query as aq
from console_bridge.audit import AuditLog


def line(ts, **kw):
    return json.dumps(dict(ts=ts, **kw), separators=(",", ":")) + "\n"


class QueryCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="a1q-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, month, *lines, mode="a"):
        with open(os.path.join(self.dir, month + ".jsonl"), mode) as f:
            f.write("".join(lines))

    def times(self, page):
        return [r["ts"] for r in page.rows]


class FilterTests(QueryCase):
    def setUp(self):
        super().setUp()
        self.write(
            "2026-12",
            line("2026-12-01T10:00:00Z", event="control", device="Mac", server="linux",
                 department_id="eng", terminal_id="t1", action="text", tier="T1", result="sent"),
            line("2026-12-02T10:00:00Z", event="control", device="iPhone", server="linux",
                 department_id="sensitive", terminal_id="t2", action="approve", tier="T3T",
                 result="refused"),
            line("2026-12-03T10:00:00Z", event="control", device="Mac", server="mac",
                 department_id="eng", terminal_id="t3", action="keys", tier="T2", result="sent"),
            line("2026-12-04T23:59:59Z", event="audit_export", device="Mac", server="linux"),
        )

    def ids(self, **kw):
        return self.times(aq.query(self.dir, aq.Filters(**kw)))

    def test_no_filter_newest_first(self):
        self.assertEqual(self.ids(), ["2026-12-04T23:59:59Z", "2026-12-03T10:00:00Z",
                                      "2026-12-02T10:00:00Z", "2026-12-01T10:00:00Z"])

    def test_each_filter(self):
        self.assertEqual(len(self.ids(device="Mac")), 3)
        self.assertEqual(self.ids(device="iPhone"), ["2026-12-02T10:00:00Z"])
        self.assertEqual(len(self.ids(server="linux")), 3)
        self.assertEqual(self.ids(department="sensitive"), ["2026-12-02T10:00:00Z"])
        self.assertEqual(self.ids(session="t3"), ["2026-12-03T10:00:00Z"])
        self.assertEqual(self.ids(action="keys"), ["2026-12-03T10:00:00Z"])
        self.assertEqual(self.ids(tier="T1"), ["2026-12-01T10:00:00Z"])
        self.assertEqual(self.ids(result="refused"), ["2026-12-02T10:00:00Z"])

    def test_filters_combine_and_any_of(self):
        self.assertEqual(self.ids(device="Mac", server="linux", action="text"),
                         ["2026-12-01T10:00:00Z"])
        self.assertEqual(len(self.ids(tier=["T1", "T2"])), 2)
        self.assertEqual(self.ids(device="Nobody"), [])

    def test_date_range(self):
        self.assertEqual(self.ids(since="2026-12-02", until="2026-12-03"),
                         ["2026-12-03T10:00:00Z", "2026-12-02T10:00:00Z"])
        self.assertEqual(self.ids(since="2026-12-04T00:00:00Z"), ["2026-12-04T23:59:59Z"])
        self.assertEqual(self.ids(until="2026-12-01"), ["2026-12-01T10:00:00Z"])  # whole day

    def test_bad_filters(self):
        for kw, field in ((dict(since="yesterday"), "since"), (dict(until="2026-13-45"), "until"),
                          (dict(since="2026-12-05", until="2026-12-01"), "until")):
            with self.assertRaises(aq.QueryError) as cm:
                aq.Filters(**kw)
            self.assertEqual(cm.exception.field, field)
        with self.assertRaises(aq.QueryError):
            aq.query(self.dir, cursor="../../etc/passwd")

    def test_unknown_field_values_do_not_match(self):
        self.write("2026-12", line("2026-12-05T00:00:00Z", event="x"))
        self.assertNotIn("2026-12-05T00:00:00Z", self.ids(device="Mac"))


class FilesAndPagingTests(QueryCase):
    def test_only_needed_month_files_are_read(self):
        self.write("2026-10", line("2026-10-05T00:00:00Z", n=1))
        self.write("2026-11", "{broken\n", line("2026-11-05T00:00:00Z", n=2))
        self.write("2026-12", line("2026-12-05T00:00:00Z", n=3))
        page = aq.query(self.dir, aq.Filters(since="2026-12-01"))
        self.assertEqual(page.malformed, 0)          # the broken November file was never opened
        self.assertEqual([r["n"] for r in page.rows], [3])
        page = aq.query(self.dir, aq.Filters(since="2026-11-01", until="2026-11-30"))
        self.assertEqual([r["n"] for r in page.rows], [2])
        self.assertEqual(page.malformed, 1)

    def test_paging_across_month_boundaries(self):
        self.write("2026-11", *[line("2026-11-%02dT00:00:00Z" % d, n=d) for d in (1, 2, 3)])
        self.write("2026-12", *[line("2026-12-%02dT00:00:00Z" % d, n=10 + d) for d in (1, 2)])
        got, cursor, pages = [], None, 0
        while True:
            page = aq.query(self.dir, limit=2, cursor=cursor)
            got += [r["n"] for r in page.rows]
            pages += 1
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertEqual(got, [12, 11, 3, 2, 1])
        self.assertEqual(pages, 3)

    def test_exact_page_has_no_next_cursor(self):
        self.write("2026-12", line("2026-12-01T00:00:00Z"), line("2026-12-02T00:00:00Z"))
        page = aq.query(self.dir, limit=2)
        self.assertEqual((len(page.rows), page.next_cursor), (2, None))

    def test_paging_is_stable_while_lines_are_appended(self):
        self.write("2026-12", *[line("2026-12-01T00:00:%02dZ" % s, n=s) for s in range(5)])
        first = aq.query(self.dir, limit=2)
        self.assertEqual([r["n"] for r in first.rows], [4, 3])
        self.write("2026-12", line("2026-12-01T00:01:00Z", n=99), line("2026-12-01T00:01:01Z", n=98))
        second = aq.query(self.dir, limit=2, cursor=first.next_cursor)
        self.assertEqual([r["n"] for r in second.rows], [2, 1])
        third = aq.query(self.dir, limit=2, cursor=second.next_cursor)
        self.assertEqual([r["n"] for r in third.rows], [0])
        self.assertIsNone(third.next_cursor)
        # a new query sees the new lines first
        self.assertEqual([r["n"] for r in aq.query(self.dir, limit=2).rows], [98, 99])

    def test_page_size_is_capped(self):
        self.write("2026-12", *[line("2026-12-01T00:00:00Z", n=i) for i in range(aq.MAX_PAGE + 20)])
        self.assertEqual(len(aq.query(self.dir, limit=10**6).rows), aq.MAX_PAGE)
        self.assertEqual(len(aq.query(self.dir, limit=0).rows), 1)

    def test_malformed_lines_are_counted_and_skipped(self):
        self.write("2026-12", line("2026-12-01T00:00:00Z", n=1), "not json\n", "\n", "[1,2]\n",
                   '{"ts": "2026-12-01T00:00:01Z", "n": \n', line("2026-12-01T00:00:02Z", n=2))
        page = aq.query(self.dir)
        self.assertEqual([r["n"] for r in page.rows], [2, 1])
        self.assertEqual(page.malformed, 3)

    def test_unfinished_last_line_is_ignored(self):
        self.write("2026-12", line("2026-12-01T00:00:00Z", n=1), '{"ts":"2026-12-01T00:00:0')
        page = aq.query(self.dir)
        self.assertEqual(([r["n"] for r in page.rows], page.malformed), ([1], 0))

    def test_missing_dir_and_odd_files(self):
        self.assertEqual(aq.query(os.path.join(self.dir, "nope")).rows, [])
        self.write("notes", "x")
        open(os.path.join(self.dir, "2026-13.jsonl"), "w").close()
        self.assertEqual(aq.query(self.dir).rows, [])

    def test_reads_what_auditlog_writes(self):
        log = AuditLog(self.dir)
        log.append({"event": "control", "action": "text", "device": "Mac"})
        rows = aq.query(self.dir, aq.Filters(device="Mac")).rows
        self.assertEqual(len(rows), 1)


class SecretCutTests(QueryCase):
    def test_secrets_are_cut_again_on_output(self):
        fake = "sk-ant-" + "x" * 30
        self.write("2026-12", line("2026-12-01T00:00:00Z", text="deploy with " + fake + " now",
                                   keys=["a", "tskey-abc123"], extra={"note": "password=hunter22x"},
                                   action="text"))
        page = aq.query(self.dir)
        blob = json.dumps(page.rows)
        self.assertNotIn("sk-ant", blob)
        self.assertNotIn("tskey", blob)
        self.assertNotIn("hunter22x", blob)
        self.assertIn("deploy with", page.rows[0]["text"])

    def test_filter_description_is_cut_too(self):
        f = aq.Filters(device="sk-ant-" + "y" * 30)
        self.assertNotIn("sk-ant", json.dumps(f.describe()))


class ExportTests(QueryCase):
    def test_csv_neutralises_formulas(self):
        self.write("2026-12", line("2026-12-01T00:00:00Z", text="=HYPERLINK(\"http://x\")", action="text",
                                   keys=["+1", "-2"], option="@SUM(A1)", device="-cmd",
                                   result="\t=1+1"))
        text = aq.to_csv(aq.query(self.dir).rows)
        import csv, io
        rows = list(csv.reader(io.StringIO(text)))
        head, row = rows[0], rows[1]
        cell = lambda name: row[head.index(name)]
        self.assertEqual(cell("text"), "'=HYPERLINK(\"http://x\")")
        self.assertEqual(cell("keys"), "'+1 -2")
        self.assertEqual(cell("option"), "'@SUM(A1)")
        self.assertEqual(cell("device"), "'-cmd")
        self.assertEqual(cell("result"), "'\t=1+1")
        for c in row:
            self.assertFalse(c.startswith(("=", "+", "-", "@")), c)

    def test_fx3_f9_sr1_columns_and_edge_cases_are_neutralised(self):
        # SR1 F9 named text, path, reason and prompt_text; also leading spaces, full-width signs
        # and a leading newline.
        self.write("2026-12", line("2026-12-01T00:00:00Z", text="  =1+1", path="@cmd|x",
                                   reason="\uff1dSUM(A1)", prompt_text="\n=2", code="-5",
                                   method="\u00a0+3", status="\uff20x"))
        import csv, io
        rows = list(csv.reader(io.StringIO(aq.to_csv(aq.query(self.dir).rows))))
        head, row = rows[0], rows[1]
        cell = lambda name: row[head.index(name)]
        for name, raw in (("text", "  =1+1"), ("path", "@cmd|x"), ("reason", "\uff1dSUM(A1)"),
                          ("prompt_text", "\n=2"), ("code", "-5"), ("method", "\u00a0+3"),
                          ("status", "\uff20x")):
            self.assertEqual(cell(name), "'" + raw, name)

    def test_fx3_f9_plain_cells_unchanged(self):
        for v in ("hello", "a=b", "1+1", "x@y", "", "'quoted"):
            self.assertEqual(aq.neutralise(v), v)

    def test_csv_columns_and_department_alias(self):
        self.write("2026-12", line("2026-12-01T00:00:00Z", department_id="eng", server_id="linux"))
        import csv, io
        rows = list(csv.reader(io.StringIO(aq.to_csv(aq.query(self.dir).rows))))
        self.assertEqual(rows[0], aq.CSV_COLUMNS)
        self.assertEqual(rows[1][rows[0].index("department")], "eng")
        self.assertEqual(rows[1][rows[0].index("server")], "linux")

    def test_export_cap_and_truncated_flag(self):
        self.write("2026-12", *[line("2026-12-01T00:00:00Z", n=i) for i in range(1203)])
        rows, truncated, _ = aq.export_rows(self.dir, max_rows=1000)
        self.assertEqual((len(rows), truncated), (1000, True))
        self.assertEqual(rows[0]["n"], 1202)
        rows, truncated, _ = aq.export_rows(self.dir, max_rows=1203)
        self.assertEqual((len(rows), truncated), (1203, False))
        rows, truncated, _ = aq.export_rows(self.dir, max_rows=5000)
        self.assertEqual((len(rows), truncated), (1203, False))

    def test_export_spans_months_and_counts_malformed(self):
        self.write("2026-11", "bad\n", line("2026-11-30T00:00:00Z", n=1))
        self.write("2026-12", line("2026-12-01T00:00:00Z", n=2))
        rows, truncated, malformed = aq.export_rows(self.dir)
        self.assertEqual(([r["n"] for r in rows], truncated, malformed), ([2, 1], False, 1))


if __name__ == "__main__":
    unittest.main()
