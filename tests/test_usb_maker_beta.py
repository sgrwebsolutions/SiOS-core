"""Run tools/usb-maker Go tests (beta.go, beta_test.go, main.go, ui.go, verify.go)."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class USBMakerBetaTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("go"), "Go is required to run USB Maker tests")
    def test_go_usb_maker(self) -> None:
        env = dict(os.environ, GOPROXY="off", CGO_ENABLED="0")
        proc = subprocess.run(
            ["go", "test", "./..."],
            cwd=ROOT / "tools" / "usb-maker",
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
