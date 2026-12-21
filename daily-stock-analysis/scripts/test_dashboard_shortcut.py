"""The macOS shortcut enables funds tracking without disturbing an existing service."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parent.parent / "运行旧版看板.command"


@unittest.skipIf(os.name == "nt" or not Path("/bin/bash").exists(), "macOS/Linux shell test")
class DashboardShortcutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.script = root / "daily-stock-analysis" / SOURCE.name
        self.script.parent.mkdir()
        shutil.copyfile(SOURCE, self.script)
        self.capture = root / "arguments.txt"
        self.fakebin = root / "bin"
        self.fakebin.mkdir()
        self.virtual = root / ".venv" / "bin" / "python3"
        self.virtual.parent.mkdir(parents=True)
        self.fallback = self.fakebin / "python3"
        self.lsof = self.fakebin / "lsof"
        for executable, label in ((self.virtual, "venv"), (self.fallback, "fallback")):
            executable.write_text(
                '#!/bin/bash\nprintf "%s\\n" "' + label + '" "$@" > "$CAPTURE"\n'
            )
            executable.chmod(0o755)
        self.lsof.write_text("#!/bin/bash\nexit 1\n")
        self.lsof.chmod(0o755)
        self.env = {
            **os.environ, "PATH": str(self.fakebin) + ":/usr/bin:/bin",
            "CAPTURE": str(self.capture),
        }

    def run_shortcut(self):
        return subprocess.run(
            ["/bin/bash", str(self.script)], env=self.env, text=True,
            capture_output=True, check=True,
        )

    def assert_launches(self, interpreter):
        self.run_shortcut()
        self.assertEqual(self.capture.read_text().splitlines(), [
            interpreter, str(self.script.parent / "scripts" / "realtime_dashboard.py"),
            "--record-funds", "--pilot-fast-track",
        ])

    def test_prefers_project_virtual_environment(self):
        self.assert_launches("venv")

    def test_falls_back_to_python3(self):
        self.virtual.unlink()
        self.assert_launches("fallback")

    def test_existing_listener_is_left_running(self):
        self.lsof.write_text("#!/bin/bash\nexit 0\n")
        result = self.run_shortcut()
        self.assertFalse(self.capture.exists())
        self.assertIn("本次未重启", result.stdout)


if __name__ == "__main__":
    unittest.main()
