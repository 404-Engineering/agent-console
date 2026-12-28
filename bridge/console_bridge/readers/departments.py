"""Department mapping file reader (plan section 3, Department).

File: ~/.config/agent-console/departments.json (path is always injectable).

    {"departments": [
        {"id": "workshop", "name": "Workshop", "folder": "agents/workshop",
         "server_id": "linux", "workspaces": ["workshop"],
         "stall_minutes": 30,            # optional, positive number
         "sensitive": false,               # optional, default false
         "start": ["herdr", "..."],      # optional recipe: a string, a list of strings (argv),
                                         # or {"argv": [...], "allow_multiple": false,
                                         #     "timeout_s": 60}   (lifecycle.py runs argv only)
         "stop": null,                   # same shapes; nothing in this module runs them
         "jobs": ["com.example.sensitive-morning", "sensitive-close.timer"]}  # optional: launchd
                                         # labels or systemd units this department owns
    ]}

Validation is strict: unknown keys, wrong types, duplicate ids and a workspace
label claimed by two departments all raise DepartmentError.
"""
import json
import re
from dataclasses import dataclass
from typing import Optional

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_KNOWN = {"id", "name", "folder", "server_id", "workspaces", "stall_minutes",
          "sensitive", "start", "stop", "jobs"}
_REQUIRED = ("id", "name", "folder", "server_id", "workspaces")


class DepartmentError(ValueError):
    """The departments file is missing, unreadable or invalid."""


@dataclass(frozen=True)
class Department:
    id: str
    name: str
    folder: str
    server_id: str
    workspaces: tuple
    stall_minutes: Optional[float] = None
    sensitive: bool = False
    start: Optional[object] = None  # str, tuple of str, or None (data only)
    stop: Optional[object] = None
    jobs: tuple = ()                # launchd labels / systemd units owned by this department


RECIPE_MAX_TIMEOUT_S = 300


@dataclass(frozen=True)
class Recipe:
    """The object form of a start/stop recipe (C3). Only lifecycle.py runs it."""
    argv: tuple
    allow_multiple: bool = False    # start: a second live session of the department is fine
    timeout_s: Optional[float] = None


def _non_empty_str(value, where):
    if not isinstance(value, str) or not value.strip():
        raise DepartmentError("%s must be a non-empty string" % where)
    return value


def _recipe(value, where):
    if value is None:
        return None
    if isinstance(value, str):
        return _non_empty_str(value, where)
    if isinstance(value, list) and value and all(isinstance(v, str) and v for v in value):
        return tuple(value)
    if isinstance(value, dict):
        unknown = set(value) - {"argv", "allow_multiple", "timeout_s"}
        if unknown:
            raise DepartmentError("%s has unknown keys: %s" % (where, ", ".join(sorted(unknown))))
        argv = value.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(v, str) and v for v in argv)):
            raise DepartmentError("%s.argv must be a non-empty list of strings" % where)
        multiple = value.get("allow_multiple", False)
        if not isinstance(multiple, bool):
            raise DepartmentError("%s.allow_multiple must be true or false" % where)
        timeout = value.get("timeout_s")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not 1 <= timeout <= RECIPE_MAX_TIMEOUT_S):
            raise DepartmentError("%s.timeout_s must be a number from 1 to %d"
                                  % (where, RECIPE_MAX_TIMEOUT_S))
        return Recipe(argv=tuple(argv), allow_multiple=multiple, timeout_s=timeout)
    raise DepartmentError("%s must be null, a string, a non-empty list of strings or an object"
                          % where)


def _parse_one(raw, index):
    where = "departments[%d]" % index
    if not isinstance(raw, dict):
        raise DepartmentError("%s must be an object" % where)
    unknown = set(raw) - _KNOWN
    if unknown:
        raise DepartmentError("%s has unknown keys: %s" % (where, ", ".join(sorted(unknown))))
    for key in _REQUIRED:
        if key not in raw:
            raise DepartmentError("%s is missing %r" % (where, key))
    dept_id = _non_empty_str(raw["id"], where + ".id")
    if not _ID_RE.match(dept_id):
        raise DepartmentError("%s.id %r must be lowercase letters, digits and dashes" % (where, dept_id))
    name = _non_empty_str(raw["name"], where + ".name")
    folder = _non_empty_str(raw["folder"], where + ".folder").strip("/")
    if folder.startswith("..") or "/../" in "/" + folder + "/":
        raise DepartmentError("%s.folder must not contain '..'" % where)
    server_id = _non_empty_str(raw["server_id"], where + ".server_id")
    ws = raw["workspaces"]
    if not isinstance(ws, list) or not all(isinstance(w, str) and w.strip() for w in ws):
        raise DepartmentError("%s.workspaces must be a list of non-empty strings" % where)
    if len(set(ws)) != len(ws):
        raise DepartmentError("%s.workspaces has duplicates" % where)
    stall = raw.get("stall_minutes")
    if stall is not None:
        if isinstance(stall, bool) or not isinstance(stall, (int, float)) or stall <= 0:
            raise DepartmentError("%s.stall_minutes must be a positive number" % where)
    sensitive = raw.get("sensitive", False)
    if not isinstance(sensitive, bool):
        raise DepartmentError("%s.sensitive must be true or false" % where)
    jobs = raw.get("jobs", [])
    if not isinstance(jobs, list) or not all(isinstance(j, str) and j.strip() for j in jobs):
        raise DepartmentError("%s.jobs must be a list of non-empty strings" % where)
    if len(set(jobs)) != len(jobs):
        raise DepartmentError("%s.jobs has duplicates" % where)
    return Department(
        id=dept_id, name=name, folder=folder, server_id=server_id, workspaces=tuple(ws),
        stall_minutes=stall, sensitive=sensitive,
        start=_recipe(raw.get("start"), where + ".start"),
        stop=_recipe(raw.get("stop"), where + ".stop"),
        jobs=tuple(jobs),
    )


def normalize_job_name(name):
    """A launchd label or systemd unit name without its `.timer` / `.service` suffix."""
    for suffix in (".timer", ".service"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def job_department_map(departments):
    """{normalised job name: department id} from every department's `jobs`."""
    return {normalize_job_name(j): d.id for d in departments for j in d.jobs}


def department_for_job(departments_or_map, label):
    """Department id that owns the job `label`, or None. Accepts a list of Department or a map."""
    mapping = departments_or_map if isinstance(departments_or_map, dict) \
        else job_department_map(departments_or_map)
    return mapping.get(normalize_job_name(label))


def parse_departments(data):
    """Validate already-decoded JSON and return a list of Department."""
    if not isinstance(data, dict) or set(data) != {"departments"}:
        raise DepartmentError('top level must be {"departments": [...]}')
    items = data["departments"]
    if not isinstance(items, list):
        raise DepartmentError('"departments" must be a list')
    depts = [_parse_one(raw, i) for i, raw in enumerate(items)]
    seen_ids = set()
    seen_ws = {}
    seen_jobs = {}
    for d in depts:
        for j in d.jobs:
            key = normalize_job_name(j)
            if key in seen_jobs:
                raise DepartmentError("job %r belongs to both %r and %r" % (j, seen_jobs[key], d.id))
            seen_jobs[key] = d.id
        if d.id in seen_ids:
            raise DepartmentError("duplicate department id %r" % d.id)
        seen_ids.add(d.id)
        for w in d.workspaces:
            if w in seen_ws:
                raise DepartmentError("workspace %r belongs to both %r and %r" % (w, seen_ws[w], d.id))
            seen_ws[w] = d.id
    return depts


def load_departments(path):
    """Read and validate the departments file at `path`."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        raise DepartmentError("cannot read %s: %s" % (path, e.strerror or e)) from e
    except ValueError as e:
        raise DepartmentError("%s is not valid JSON: %s" % (path, e)) from e
    return parse_departments(data)


def match_department(departments, workspace_label=None, cwd=None):
    """Return the department id for a session, or None.

    1. workspace label equals one of a department's `workspaces` (exact match);
    2. otherwise `cwd` contains the department's folder (e.g. `agents/workshop`)
       as whole path components; the longest folder wins.
    """
    if workspace_label:
        for d in departments:
            if workspace_label in d.workspaces:
                return d.id
    if cwd:
        padded = "/" + "/".join(p for p in str(cwd).split("/") if p) + "/"
        best = None
        for d in departments:
            if ("/" + d.folder + "/") in padded:
                if best is None or len(d.folder) > len(best.folder):
                    best = d
        if best is not None:
            return best.id
    return None
