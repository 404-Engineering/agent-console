import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import tempfile
import unittest

from console_bridge.readers import departments as d

HERE = os.path.dirname(__file__)
EXAMPLE = os.path.join(HERE, "..", "examples", "departments.example.json")


def one(**over):
    base = {"id": "eng", "name": "Eng", "folder": "agents/eng", "server_id": "linux", "workspaces": ["eng"]}
    base.update(over)
    return {"departments": [base]}


class DepartmentTests(unittest.TestCase):
    def test_example_file_loads(self):
        depts = d.load_departments(EXAMPLE)
        ids = [x.id for x in depts]
        self.assertIn("workshop", ids)
        self.assertTrue(next(x for x in depts if x.id == "sensitive-team").sensitive)
        self.assertEqual(next(x for x in depts if x.id == "workshop").stall_minutes, 30)

    def test_defaults(self):
        dep = d.parse_departments(one())[0]
        self.assertFalse(dep.sensitive)
        self.assertIsNone(dep.stall_minutes)
        self.assertIsNone(dep.start)

    def test_recipes_as_data(self):
        dep = d.parse_departments(one(start=["a", "b"], stop="x"))[0]
        self.assertEqual(dep.start, ("a", "b"))
        self.assertEqual(dep.stop, "x")

    def test_invalid(self):
        bad = [
            [], {"departments": {}}, {"departments": [], "x": 1}, {"departments": ["x"]},
            one(extra=1), one(id="Bad Id"), one(id=""), one(name=3), one(folder="../x"),
            one(workspaces="eng"), one(workspaces=[""]), one(workspaces=["a", "a"]),
            one(stall_minutes=0), one(stall_minutes=True), one(sensitive="yes"),
            one(start=[]), one(start=[1]), one(start=5),
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(d.DepartmentError):
                    d.parse_departments(data)

    def test_missing_required(self):
        data = one()
        del data["departments"][0]["server_id"]
        with self.assertRaises(d.DepartmentError):
            d.parse_departments(data)

    def test_duplicates(self):
        a = one()["departments"][0]
        with self.assertRaises(d.DepartmentError):
            d.parse_departments({"departments": [a, dict(a, workspaces=["other"])]})
        with self.assertRaises(d.DepartmentError):
            d.parse_departments({"departments": [a, dict(a, id="other")]})  # same workspace

    def test_load_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(d.DepartmentError):
                d.load_departments(os.path.join(tmp, "missing.json"))
            p = os.path.join(tmp, "bad.json")
            with open(p, "w") as f:
                f.write("{nope")
            with self.assertRaises(d.DepartmentError):
                d.load_departments(p)
            p2 = os.path.join(tmp, "ok.json")
            with open(p2, "w") as f:
                json.dump(one(), f)
            self.assertEqual(d.load_departments(p2)[0].id, "eng")

    def test_matcher(self):
        depts = d.load_departments(EXAMPLE)
        m = lambda label=None, cwd=None: d.match_department(depts, label, cwd)
        self.assertEqual(m("sensitive-manager"), "sensitive-team")  # label first
        self.assertEqual(m("nothing", "/home/user/agents/workshop/notes"), "workshop")
        self.assertEqual(m(None, "/Users/x/agents/research"), "research")
        self.assertEqual(m("coordinator", "/home/user/agents/workshop"), "coordinator")  # label beats cwd
        self.assertIsNone(m("nothing", "/home/user/projects/agent-console"))
        self.assertIsNone(m(None, "/home/user/agents/workshop-old"))  # whole components only
        self.assertIsNone(m(None, None))
        self.assertEqual(m(None, "/a/agents/workshop/"), "workshop")


if __name__ == "__main__":
    unittest.main()
