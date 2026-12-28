"""G1: lifecycle argv is masked in the audit log too, and every line keeps `argv_hash`, the
SHA-256 of the raw argv. The command that runs is still the raw argv (fake runner only).
Secrets here are fakes (the same values as test_fx4)."""
import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import hashlib
import json
import os
import unittest

from console_bridge import audit_query as aq
from console_bridge import control
from tests import test_routes_lifecycle as rl
from tests.test_control_routes import RoutesCase
from tests.test_fx4 import MASKED_ARGV, RAW_ARGV, SECRET_DEPTS, SECRET_ITEM, SPLIT_VALUE

RAW_HASH = hashlib.sha256(json.dumps(RAW_ARGV, separators=(",", ":")).encode("utf-8")).hexdigest()


class FailRunner(rl.Runner):
    def __call__(self, argv, cwd, env, timeout):
        super().__call__(argv, cwd, env, timeout)
        return rl.RunResult(3, "boom\n")


class AuditArgvMasked(RoutesCase):
    runner_cls = rl.Runner

    def runtime_kwargs(self):
        self.runner = self.runner_cls()
        return {"lifecycle_runner": self.runner, "lifecycle_home": rl.HOME,
                "lifecycle_push_async": False}

    def setUp(self):
        super().setUp()
        rl.write(self.config.departments_path, json.dumps(SECRET_DEPTS))
        os.makedirs(os.path.join(self.config.agents_root, "ops"), exist_ok=True)

    def raw_audit_text(self):
        out = ""
        for name in sorted(os.listdir(self.config.audit_dir)):
            with open(os.path.join(self.config.audit_dir, name), encoding="utf-8") as f:
                out += f.read()
        return out

    def argv_lines(self):
        return [l for l in self.audit_lines() if "argv" in l]

    def start(self):
        status, body = self.post("/v1/departments/ops/start", {})
        self.assertEqual(status, 202, body)
        return body["pending"]

    def assert_masked_with_hash(self, lines):
        self.assertTrue(lines)
        for l in lines:
            self.assertEqual(l["argv"], MASKED_ARGV, l)
            self.assertEqual(l["argv_hash"], RAW_HASH, l)
        raw = self.raw_audit_text()
        self.assertNotIn(SPLIT_VALUE, raw)
        self.assertNotIn(SECRET_ITEM, raw)

    def test_pending_running_done_lines_masked_hash_kept_and_raw_argv_runs(self):
        p = self.start()
        status, done = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"], "typed_name": "Ops"})
        self.assertEqual(status, 200, done)
        # confirm still matches on the pending hash and the runner gets the raw argv
        self.assertEqual(self.runner.calls,
                         [(tuple(RAW_ARGV), os.path.join(self.config.agents_root, "ops"))])
        lines = self.argv_lines()
        self.assertEqual([l["result"] for l in lines], ["pending", "running", "done"])
        self.assert_masked_with_hash(lines)
        # the public pending answer is unchanged (FX4): masked argv, no argv_hash
        self.assertEqual(p["argv"], MASKED_ARGV)
        self.assertNotIn("argv_hash", p)

    def test_refused_confirm_lines_masked_hash_kept(self):
        p = self.start()
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": "0" * 64, "typed_name": "Ops"})
        self.assertEqual(status, 409, body)
        self.assertEqual(self.runner.calls, [])
        p2 = self.start()
        status, body = self.post("/v1/confirm", {"id": p2["id"], "hash": p2["hash"], "typed_name": "x"})
        self.assertEqual(status, 409, body)
        lines = self.argv_lines()
        self.assertEqual([(l["result"], l.get("code")) for l in lines],
                         [("pending", None), ("refused", "hash_mismatch"),
                          ("pending", None), ("refused", "typed_name_wrong")])
        self.assert_masked_with_hash(lines)

    def test_audit_query_and_export_keep_hash_intact(self):
        p = self.start()
        self.assertEqual(self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"],
                                                   "typed_name": "Ops"})[0], 200)
        # the module re-filter (AP2 cut) leaves the hash alone and the argv still masked
        rows = [r for r in aq.query(self.config.audit_dir).rows if "argv" in r]
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual((r["argv"], r["argv_hash"]), (MASKED_ARGV, RAW_HASH))
        rows, _, _ = aq.export_rows(self.config.audit_dir)
        self.assertEqual({r["argv_hash"] for r in rows if "argv" in r}, {RAW_HASH})
        # and over HTTP: list and JSON export
        status, listing = self.request("GET", "/v1/audit?action=department_start")
        self.assertEqual(status, 200, listing)
        got = [r for r in listing["rows"] if "argv" in r]
        self.assertEqual(len(got), 3)
        self.assertEqual({r["argv_hash"] for r in got}, {RAW_HASH})
        status, export = self.request("GET", "/v1/audit/export?format=json&action=department_start")
        self.assertEqual(status, 200, export)
        got = [r for r in export["rows"] if "argv" in r]
        self.assertEqual(len(got), 3)
        self.assertEqual({r["argv_hash"] for r in got}, {RAW_HASH})
        self.assertNotIn(SPLIT_VALUE, json.dumps(listing) + json.dumps(export))


class AuditArgvMaskedFailedRun(AuditArgvMasked):
    runner_cls = FailRunner

    def test_pending_running_done_lines_masked_hash_kept_and_raw_argv_runs(self):
        p = self.start()
        status, body = self.post("/v1/confirm", {"id": p["id"], "hash": p["hash"], "typed_name": "Ops"})
        self.assertEqual(status, 502, body)
        self.assertEqual(self.runner.calls,
                         [(tuple(RAW_ARGV), os.path.join(self.config.agents_root, "ops"))])
        lines = self.argv_lines()
        self.assertEqual([l["result"] for l in lines], ["pending", "running", "failed"])
        self.assert_masked_with_hash(lines)

    test_refused_confirm_lines_masked_hash_kept = None
    test_audit_query_and_export_keep_hash_intact = None


class ArgvHashUnit(unittest.TestCase):
    def test_argv_hash_is_sha256_of_compact_json_of_raw_argv(self):
        self.assertEqual(control.argv_hash(RAW_ARGV), RAW_HASH)
        self.assertEqual(control.argv_hash(tuple(RAW_ARGV)), RAW_HASH)
        self.assertNotEqual(control.argv_hash(MASKED_ARGV), RAW_HASH)
        # non-ASCII items are hashed as UTF-8 (ensure_ascii=False, as action_hash)
        argv = ["run", "caf\u00e9"]
        self.assertEqual(control.argv_hash(argv), hashlib.sha256(
            '["run","caf\u00e9"]'.encode("utf-8")).hexdigest())

    def test_lifecycle_fields_forms(self):
        raw = {"department": "ops", "argv": RAW_ARGV}
        self.assertEqual(control.lifecycle_fields(raw), {"department_id": "ops", "argv": RAW_ARGV})
        self.assertEqual(control.lifecycle_fields(raw, mask=True),
                         {"department_id": "ops", "argv": MASKED_ARGV})
        self.assertEqual(control.Controller._payload_fields(control.DEPARTMENT_START, raw),
                         {"department_id": "ops", "argv": MASKED_ARGV, "argv_hash": RAW_HASH})
        stop = {"department": "ops", "text": "/exit"}         # session stop: no argv, no hash
        self.assertEqual(control.Controller._payload_fields(control.SESSION_STOP, stop),
                         {"department_id": "ops", "text": "/exit"})

    def test_audit_cut_keeps_argv_hash_but_cuts_a_secret_in_it(self):
        self.assertEqual(aq.cut({"argv_hash": RAW_HASH})["argv_hash"], RAW_HASH)
        self.assertEqual(aq.cut({"argv_hash": "glpat-abcdefghij1234567890"})["argv_hash"], "[hidden]")
        self.assertEqual(aq.cut({"argv": MASKED_ARGV})["argv"], MASKED_ARGV)


if __name__ == "__main__":
    unittest.main()
