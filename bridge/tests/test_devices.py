import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import json
import os
import stat
import tempfile
import unittest

from console_bridge.devices import (Device, DeviceList, DeviceListError, add_device,
                                    load_devices, remove_device, save_devices)

SELF = "nSELF1CNTRL"


class DevicesFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "agent-console")
        self.path = os.path.join(self.dir, "devices.json")

    def write_raw(self, data):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(data, f)

    def test_missing_is_empty(self):
        self.assertEqual(load_devices(self.path, SELF), [])
        with self.assertRaises(DeviceListError):
            load_devices(self.path, SELF, missing_ok=False)

    def test_save_load_modes(self):
        save_devices(self.path, [Device("Mac", "nMAC1CNTRL")], SELF)
        self.assertEqual(load_devices(self.path, SELF), [Device("Mac", "nMAC1CNTRL")])
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_loose_folder_tightened(self):
        os.makedirs(self.dir, mode=0o755)
        os.chmod(self.dir, 0o755)
        save_devices(self.path, [], SELF)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)

    def test_self_node_refused_on_load(self):
        self.write_raw({"devices": [{"name": "Linux", "node": SELF}]})
        with self.assertRaisesRegex(DeviceListError, "own node"):
            load_devices(self.path, SELF)

    def test_self_node_refused_on_save(self):
        with self.assertRaisesRegex(DeviceListError, "own node"):
            save_devices(self.path, [Device("Linux", SELF)], SELF)
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(DeviceListError):
            add_device(self.path, "Linux", SELF, SELF)

    def test_invalid_lists(self):
        bad = [
            [], {"devices": {}}, {"devices": [], "x": 1},
            {"devices": [{"name": "A"}]}, {"devices": [{"name": "A", "node": "n!"}]},
            {"devices": [{"name": "", "node": "nA1CNTRL"}]},
            {"devices": [{"name": " A", "node": "nA1CNTRL"}]},
            {"devices": [{"name": "A", "node": "nA1CNTRL"}, {"name": "A", "node": "nB1CNTRL"}]},
            {"devices": [{"name": "A", "node": "nA1CNTRL"}, {"name": "B", "node": "nA1CNTRL"}]},
            {"devices": [{"name": "A", "node": "nA1CNTRL", "role": "admin"}]},
        ]
        for data in bad:
            self.write_raw(data)
            with self.subTest(data=data), self.assertRaises(DeviceListError):
                load_devices(self.path, SELF)

    def test_add_remove(self):
        add_device(self.path, "Mac", "nMAC1CNTRL", SELF)
        add_device(self.path, "iPhone", "nIPH1CNTRL", SELF)
        with self.assertRaises(DeviceListError):
            add_device(self.path, "Mac", "nOTHER1CNTRL", SELF)
        remove_device(self.path, "Mac", SELF)
        self.assertEqual(load_devices(self.path, SELF), [Device("iPhone", "nIPH1CNTRL")])
        with self.assertRaises(DeviceListError):
            remove_device(self.path, "Mac", SELF)

    def test_example_file_is_valid(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(len(load_devices(os.path.join(here, "examples", "devices.example.json"),
                                          SELF)), 3)


class DeviceListReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "devices.json")
        self.logs = []
        self.dl = DeviceList(self.path, SELF, log=self.logs.append)

    def bump(self):
        # Make sure the mtime changes even on coarse-timestamp file systems.
        st = os.stat(self.path)
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    def test_hot_reload(self):
        self.assertEqual(self.dl.current(), ({}, None))
        save_devices(self.path, [Device("Mac", "nMAC1CNTRL")], SELF)
        self.assertEqual(self.dl.current(), ({"nMAC1CNTRL": "Mac"}, None))
        save_devices(self.path, [Device("iPad", "nIPAD1CNTRL")], SELF)
        self.bump()
        self.assertEqual(self.dl.current(), ({"nIPAD1CNTRL": "iPad"}, None))
        os.unlink(self.path)
        self.assertEqual(self.dl.current(), ({}, None))

    def test_in_place_edit_detected(self):
        save_devices(self.path, [Device("Mac", "nMAC1CNTRL")], SELF)
        self.dl.current()
        with open(self.path, "w") as f:  # same inode, edited in place
            json.dump({"devices": [{"name": "Mac2", "node": "nMAC2CNTRL"}]}, f)
        self.bump()
        self.assertEqual(self.dl.current()[0], {"nMAC2CNTRL": "Mac2"})

    def test_invalid_file_fails_closed(self):
        save_devices(self.path, [Device("Mac", "nMAC1CNTRL")], SELF)
        self.assertEqual(self.dl.current()[0], {"nMAC1CNTRL": "Mac"})
        with open(self.path, "w") as f:  # someone hand-adds the server itself
            json.dump({"devices": [{"name": "Mac", "node": "nMAC1CNTRL"},
                                   {"name": "Linux", "node": SELF}]}, f)
        self.bump()
        devices, err = self.dl.current()
        self.assertEqual(devices, {})
        self.assertIn("own node", err)
        self.assertEqual(len(self.logs), 1)
        self.dl.current()  # unchanged file: no reload, no second log line
        self.assertEqual(len(self.logs), 1)


if __name__ == "__main__":
    unittest.main()
