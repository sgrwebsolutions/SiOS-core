"""CI budget: weak-PC onboarding ready screen stays within 140 MB PSS."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path


def _pss_kb(pid: int) -> int:
    path = Path(f"/proc/{pid}/smaps_rollup")
    if not path.is_file():
        return -1
    for line in path.read_text().splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1])
    return -1


@unittest.skipUnless(shutil.which("xvfb-run") and shutil.which("Xvfb"), "Xvfb not installed")
class TestWeakOnboardingMemoryBudget(unittest.TestCase):
    def test_weak_ready_screen_within_140mb_pss(self) -> None:
        script = r'''
import os, time
from pathlib import Path
os.environ["SIOS_GLASS_LITE"] = "1"
os.environ["GSK_RENDERER"] = "cairo"
os.environ["SIOS_GLASS_RENDERER"] = "frames"
state = Path("/tmp/sios-budget.state")
state.write_text("first-boot-ready\n")
os.environ["SIOS_UI_STATE_FILE"] = str(state)
os.environ["SIOS_HOME"] = "/tmp/sios-budget-home"
os.environ["GDK_BACKEND"] = "x11"
from gi.repository import GLib
from sios.ui.app import launch_breath_ui
import threading

def stop():
    time.sleep(5)
    pid = os.getpid()
    pss = -1
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        if line.startswith("Pss:"):
            pss = int(line.split()[1])
    Path("/tmp/sios-budget-pss.txt").write_text(str(pss))
    os._exit(0)

threading.Thread(target=stop, daemon=True).start()
launch_breath_ui(fullscreen=False)
'''
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        Path("/tmp/sios-budget-pss.txt").unlink(missing_ok=True)
        proc = subprocess.run(
            ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", "python3", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        pss_path = Path("/tmp/sios-budget-pss.txt")
        self.assertTrue(pss_path.is_file(), proc.stderr[-500:])
        pss_kb = int(pss_path.read_text().strip())
        self.assertGreater(pss_kb, 1000)
        self.assertLessEqual(pss_kb, 140 * 1024, f"weak onboarding PSS {pss_kb} kB exceeds 140 MB")


if __name__ == "__main__":
    unittest.main()
