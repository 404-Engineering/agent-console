"""Device list: ~/.config/agent-console/devices.json.

Format: {"devices": [{"name": "iPhone", "node": "nEXAMPLE1CNTRL"}, ...]}

- The server's own node is never allowed in its own list (S3: local processes and SSH
  tunnels appear as the server's own node). Loading or saving such a list is refused.
- `DeviceList` reloads the file when it changes (mtime, size or inode), with no restart.
  If the file is invalid, it fails closed: no device is allowed until it is fixed.
- Writes are atomic (temp file in the same folder + os.replace), file 0600, folder 0700.
"""
import dataclasses
import json
import os
import sys
import tempfile
import threading

from .config import is_valid_node_id

MAX_NAME_LEN = 64


class DeviceListError(ValueError):
    """The device list is invalid or cannot be read or written."""


@dataclasses.dataclass(frozen=True)
class Device:
    name: str
    node: str


def _check_name(name):
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        raise DeviceListError("device name must be non-empty with no leading/trailing spaces")
    if len(name) > MAX_NAME_LEN or not name.isprintable():
        raise DeviceListError(f"device name must be printable and at most {MAX_NAME_LEN} characters")


def validate_devices(devices, self_node):
    """Check a list of Device; raise DeviceListError. Refuses self_node."""
    names, nodes = set(), set()
    for d in devices:
        _check_name(d.name)
        if not is_valid_node_id(d.node):
            raise DeviceListError(f"device {d.name!r}: node must be a VPN node ID")
        if d.node == self_node:
            raise DeviceListError(f"device {d.name!r} is this server's own node; "
                                  "a server must never be in its own device list")
        if d.name in names:
            raise DeviceListError(f"duplicate device name {d.name!r}")
        if d.node in nodes:
            raise DeviceListError(f"device {d.name!r}: node already listed under another name")
        names.add(d.name)
        nodes.add(d.node)


def parse_devices(data, self_node):
    if not isinstance(data, dict) or set(data) != {"devices"} or not isinstance(data["devices"], list):
        raise DeviceListError('device list must be {"devices": [{"name": ..., "node": ...}, ...]}')
    out = []
    for entry in data["devices"]:
        if not isinstance(entry, dict) or set(entry) != {"name", "node"}:
            raise DeviceListError('each device must be {"name": ..., "node": ...}')
        out.append(Device(entry["name"], entry["node"]))
    validate_devices(out, self_node)
    return out


def load_devices(path, self_node, missing_ok=True):
    """Read and validate the list. A missing file is an empty list when missing_ok."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        if missing_ok:
            return []
        raise DeviceListError(f"device list not found: {path}")
    except json.JSONDecodeError as e:
        raise DeviceListError(f"device list {path} is not valid JSON: {e}")
    except OSError as e:
        raise DeviceListError(f"cannot read device list {path}: {e.strerror or e}")
    return parse_devices(data, self_node)


def ensure_private_dir(path):
    """Create `path` with mode 0700 if needed; tighten it to 0700 if it is looser."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o700)


def save_devices(path, devices, self_node):
    """Validate, then write atomically with mode 0600 (folder 0700)."""
    validate_devices(devices, self_node)
    folder = os.path.dirname(os.path.abspath(path))
    ensure_private_dir(folder)
    body = json.dumps({"devices": [{"name": d.name, "node": d.node} for d in devices]},
                      indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".devices-", suffix=".tmp", dir=folder)  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add_device(path, name, node, self_node):
    devices = load_devices(path, self_node)
    if any(d.name == name for d in devices):
        raise DeviceListError(f"a device named {name!r} is already listed")
    devices.append(Device(name, node))
    save_devices(path, devices, self_node)
    return devices


def remove_device(path, name, self_node):
    devices = load_devices(path, self_node)
    kept = [d for d in devices if d.name != name]
    if len(kept) == len(devices):
        raise DeviceListError(f"no device named {name!r}")
    save_devices(path, kept, self_node)
    return kept


class DeviceList:
    """The live device list for the server. Thread-safe; reloads when the file changes."""

    def __init__(self, path, self_node, log=None):
        self.path = path
        self.self_node = self_node
        self._lock = threading.Lock()
        self._key = None          # (mtime_ns, size, inode) of the loaded file, or "missing"
        self._by_node = {}
        self._error = None
        self._log = log or (lambda msg: print(f"console-bridge: {msg}", file=sys.stderr))

    def _file_key(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return "missing"
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def current(self):
        """Return (mapping node -> name, error or None). On error the mapping is empty."""
        with self._lock:
            try:
                key = self._file_key()
            except OSError as e:
                key = ("error", str(e))
            if key != self._key:
                self._key = key
                try:
                    devices = load_devices(self.path, self.self_node)
                    self._by_node = {d.node: d.name for d in devices}
                    self._error = None
                except DeviceListError as e:
                    self._by_node, self._error = {}, str(e)  # fail closed
                    self._log(f"device list refused, no device allowed until fixed: {e}")
            return dict(self._by_node), self._error
