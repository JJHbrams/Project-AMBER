import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "installer" / "assemble_mcp_bridge_plugins.py"


def _run(bridge, out, discovery):
    return subprocess.run([sys.executable, str(SCRIPT), "--bridge-dir", str(bridge), "--output", str(out),
                           "--discovery", str(discovery)], capture_output=True, text=True)


class AssembleBridgePluginsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bridge = self.tmp / "bridge"
        (self.bridge / "_internal").mkdir(parents=True)
        (self.bridge / "engram-mcp-bridge.exe").write_bytes(b"x")
        (self.bridge / "_internal" / "a.dll").write_bytes(b"y")
        (self.bridge / "bridge.json").write_text("{}")

    def test_copies_whole_onedir_folder_per_provider(self):
        out = self.tmp / "out"
        result = _run(self.bridge, out, self.tmp / "d.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        for provider in ("claude", "codex"):
            exe = out / provider / "bridge" / "engram-mcp-bridge.exe"
            self.assertTrue(exe.is_file())
            self.assertTrue((out / provider / "bridge" / "_internal" / "a.dll").is_file())
            entry = json.loads((out / provider / ".mcp.json").read_text())["mcpServers"]["engram"]
            self.assertEqual(Path(entry["command"]), exe.resolve())

    def test_lone_exe_without_internal_is_rejected(self):
        for path in (self.bridge / "_internal" / "a.dll",):
            path.unlink()
        (self.bridge / "_internal").rmdir()
        result = _run(self.bridge, self.tmp / "out", self.tmp / "d.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("_internal", result.stderr)


if __name__ == "__main__":
    unittest.main()
