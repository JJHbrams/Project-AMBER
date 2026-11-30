"""Settings-window autostart toggle: HKCU Run value (winreg faked, real registry untouched)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import overlay.settings_window as sw


class _FakeKey:
    def __init__(self, store, path):
        self.store, self.path = store, path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values = {}  # (subpath, name) -> value

    def OpenKey(self, root, sub, reserved=0, access=0):
        if not any(k[0] == sub for k in self.values):
            raise FileNotFoundError(sub)
        return _FakeKey(self, sub)

    def CreateKeyEx(self, root, sub, reserved=0, access=0):
        return _FakeKey(self, sub)

    def QueryValueEx(self, key, name):
        try:
            return self.values[(key.path, name)], self.REG_SZ
        except KeyError:
            raise FileNotFoundError(name)

    def SetValueEx(self, key, name, reserved, kind, value):
        self.values[(key.path, name)] = value

    def DeleteValue(self, key, name):
        try:
            del self.values[(key.path, name)]
        except KeyError:
            raise FileNotFoundError(name)


class AutostartRunKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.reg = FakeWinreg()
        self.startup = self.tmp / "Startup"
        self.startup.mkdir()
        self.exe = self.tmp / "app" / "engram-overlay.exe"
        self.exe.parent.mkdir()
        self.exe.write_bytes(b"")
        self.record = self.tmp / ".engram" / "joint-startup.json"
        patches = [
            patch.object(sw, "_winreg", return_value=self.reg),
            patch.object(sw, "_STARTUP_DIR", self.startup),
            patch.object(sw, "_STARTUP_LINK", self.startup / "AMBER (ENGRAM).lnk"),
            patch.object(sw, "_LEGACY_STARTUP_LINK", self.startup / "engram-overlay.lnk"),
            patch.object(sw, "_JOINT_STARTUP_RECORD", self.record),
            patch.object(sw, "_resolve_overlay_target", return_value=self.exe),
            patch.dict("os.environ", {"ENGRAM_TEST_RUN_KEY": ""}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.run_key = sw._RUN_KEY_SUBPATH
        self.approved = sw._APPROVED_KEY_SUBPATH

    def run_value(self):
        return self.reg.values.get((self.run_key, sw._HOST_RUN_NAME))

    def test_command_format_matches_installer(self):
        self.assertEqual(sw._format_host_run_command(r"C:\a b\x.exe"), '"' + r"C:\a b\x.exe" + '"')
        self.assertEqual(sw._format_host_run_command("C:/x.exe", "--flag"), '"C:/x.exe" --flag')

    def test_off_when_nothing_registered(self):
        self.assertFalse(sw._is_autostart_enabled())

    def test_on_writes_run_value_and_record(self):
        sw._set_autostart(True)
        self.assertEqual(self.run_value(), f'"{self.exe}"')
        self.assertTrue(sw._is_autostart_enabled())
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(rec["host_run"], f'"{self.exe}"')
        self.assertEqual(rec["run_name"], "AMBER (ENGRAM) Host")
        self.assertEqual(rec["version"], 2)

    def test_on_preserves_external_in_record_and_installer_host(self):
        other = self.tmp / "inst" / "engram-overlay.exe"
        other.parent.mkdir()
        other.write_bytes(b"")
        self.record.parent.mkdir()
        self.record.write_text(json.dumps({"owner": "engram-joint-startup-v1", "version": 2,
                                           "host": str(other), "arguments": "", "external": '"x" --provider'}))
        sw._set_autostart(True)
        self.assertEqual(self.run_value(), f'"{other}"')
        self.assertEqual(json.loads(self.record.read_text())["external"], '"x" --provider')

    def test_off_deletes_run_value_and_links(self):
        sw._set_autostart(True)
        (self.startup / "AMBER (ENGRAM).lnk").write_bytes(b"")
        (self.startup / "engram-overlay.lnk").write_bytes(b"")
        sw._set_autostart(False)
        self.assertIsNone(self.run_value())
        self.assertFalse(any(self.startup.iterdir()))
        self.assertFalse(sw._is_autostart_enabled())
        sw._set_autostart(False)  # idempotent

    def test_user_disabled_in_startup_apps_reads_as_off(self):
        sw._set_autostart(True)
        self.reg.values[(self.approved, sw._HOST_RUN_NAME)] = bytes([3, 0, 0, 0])
        self.assertFalse(sw._is_autostart_enabled())
        self.reg.values[(self.approved, sw._HOST_RUN_NAME)] = bytes([2, 0, 0, 0])
        self.assertTrue(sw._is_autostart_enabled())

    def test_explicit_on_clears_user_disabled_marker(self):
        sw._set_autostart(True)
        self.reg.values[(self.approved, sw._HOST_RUN_NAME)] = bytes([3, 0, 0, 0])
        sw._set_autostart(True)
        self.assertNotIn((self.approved, sw._HOST_RUN_NAME), self.reg.values)
        self.assertTrue(sw._is_autostart_enabled())

    def test_legacy_lnk_only_shows_on_then_migrates_without_both(self):
        lnk = self.startup / "AMBER (ENGRAM).lnk"
        lnk.write_bytes(b"")
        self.assertTrue(sw._is_autostart_enabled())
        self.assertIsNone(self.run_value())
        sw._set_autostart(True)
        self.assertEqual(self.run_value(), f'"{self.exe}"')
        self.assertFalse(lnk.exists())

    def test_legacy_lnk_kept_when_no_target_found(self):
        lnk = self.startup / "AMBER (ENGRAM).lnk"
        lnk.write_bytes(b"")
        with patch.object(sw, "_resolve_overlay_target", return_value=None):
            sw._set_autostart(True)  # must not raise or drop the only registration
        self.assertTrue(lnk.exists())
        self.assertIsNone(self.run_value())

    def test_no_target_and_nothing_registered_raises(self):
        with patch.object(sw, "_resolve_overlay_target", return_value=None):
            with self.assertRaises(RuntimeError):
                sw._set_autostart(True)

    def test_test_run_key_override_is_used(self):
        with patch.dict("os.environ", {"ENGRAM_TEST_RUN_KEY": r"HKCU:\Software\EngramTest\Run"}):
            sw._set_autostart(True)
            self.assertEqual(self.reg.values[(r"Software\EngramTest\Run", sw._HOST_RUN_NAME)], f'"{self.exe}"')
        self.assertIsNone(self.run_value())


if __name__ == "__main__":
    unittest.main()
