"""Approved app-install refreshes missing apt lists only when Connected and online."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "scripts" / "build_iso.sh"


def _helper_source() -> str:
    text = BUILD.read_text(encoding="utf-8")
    start = text.index("cat > /usr/local/libexec/sios-priv-helper <<'HELPER_EOF'")
    start = text.index("\n", start) + 1
    end = text.index("\nHELPER_EOF", start)
    return text[start:end] + "\n"


class AppInstallAptListsTests(unittest.TestCase):
    def test_helper_refreshes_missing_lists_only_when_connected_and_online(self) -> None:
        src = _helper_source()
        app = src.split("app-install)", 1)[1].split("apt-remove)", 1)[0]
        self.assertIn("apt-get update", app)
        self.assertIn("timeout 90", app)
        self.assertIn("connected", app)
        self.assertIn("Local mode", app)
        self.assertIn("offline", app)
        self.assertIn("Nothing was installed", app)
        self.assertLess(app.index("apt-get update"), app.index("apt-get install"))

    def test_build_still_drops_packaged_apt_lists(self) -> None:
        text = BUILD.read_text(encoding="utf-8")
        self.assertIn("rm -rf /var/lib/apt/lists/*", text)


if __name__ == "__main__":
    unittest.main()


def _run_helper(lists_dir: Path, home: Path, *, offline: bool = False) -> subprocess.CompletedProcess[str]:
    helper = Path(tempfile.mkdtemp(prefix="sios-helper-")) / "sios-priv-helper"
    helper.write_text(_helper_source(), encoding="utf-8")
    helper.chmod(0o755)
    env = os.environ.copy()
    env["SIOS_HOME"] = str(home)
    if offline:
        env["SIOS_OFFLINE"] = "1"
    else:
        env.pop("SIOS_OFFLINE", None)
    cmd = [
        "bwrap",
        "--bind", "/", "/",
        "--dev", "/dev",
        "--bind", str(lists_dir), "/var/lib/apt/lists",
        str(helper),
        "app-install",
        "xdotool",
    ]
    return subprocess.run(cmd, capture_output=True, text=True, env=env, check=False, timeout=120)


@unittest.skipUnless(os.path.exists("/usr/bin/bwrap"), "bubblewrap is required to isolate apt lists")
class AppInstallAptListsBehaviorTests(unittest.TestCase):
    def _home(self, mode: str) -> Path:
        home = Path(tempfile.mkdtemp(prefix="sios-mode-"))
        (home / "config.json").write_text(json_mode(mode), encoding="utf-8")
        return home

    def test_missing_lists_local_mode_installs_nothing(self) -> None:
        lists = Path(tempfile.mkdtemp(prefix="sios-lists-"))
        proc = _run_helper(lists, self._home("local"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Local mode", proc.stderr)
        self.assertIn("Nothing was installed", proc.stderr)
        self.assertEqual(list(lists.iterdir()), [])

    def test_missing_lists_connected_offline_installs_nothing(self) -> None:
        lists = Path(tempfile.mkdtemp(prefix="sios-lists-"))
        proc = _run_helper(lists, self._home("connected"), offline=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("offline", proc.stderr)
        self.assertIn("Nothing was installed", proc.stderr)
        self.assertEqual(list(lists.iterdir()), [])

    def test_stale_lists_local_mode_installs_nothing(self) -> None:
        lists = Path(tempfile.mkdtemp(prefix="sios-lists-"))
        stale = lists / "Packages"
        stale.write_text("x", encoding="utf-8")
        old = stale.stat().st_mtime - 3 * 86400
        os.utime(stale, (old, old))
        proc = _run_helper(lists, self._home("local"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Local mode", proc.stderr)
        self.assertEqual(stale.read_text(encoding="utf-8"), "x")

    def test_missing_lists_connected_online_refreshes_before_install(self) -> None:
        lists = Path(tempfile.mkdtemp(prefix="sios-lists-"))
        proc = _run_helper(lists, self._home("connected"))
        refreshed = [p for p in lists.iterdir() if p.is_file() and p.name != "lock"]
        self.assertTrue(refreshed, proc.stderr)
        self.assertNotIn("Local mode", proc.stderr)
        self.assertNotIn("Could not refresh package lists", proc.stderr)


def json_mode(mode: str) -> str:
    return '{"mode": "%s"}\n' % mode
