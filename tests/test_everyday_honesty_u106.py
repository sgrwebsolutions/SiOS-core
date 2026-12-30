"""Unit tests for Upgrade 106: Everyday task honesty, tool caching, fast preflight, and ISO diet (ADR 0182)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from sios.core.everyday_controls import (
    clear_tool_cache,
    default_run_cmd,
    find_tool,
    set_command_runner,
    take_screenshot,
)
from sios.core.everyday_tasks import set_night_light, set_power_profile

REPO_ROOT = Path(__file__).resolve().parent.parent


class EverydayHonestyU106Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u106-")
        self.base = Path(self._td.name) / "sios_home"
        self.base.mkdir(parents=True, exist_ok=True)
        clear_tool_cache()

    def tearDown(self) -> None:
        set_command_runner(None)
        clear_tool_cache()
        self._td.cleanup()

    def test_01_night_light_honest_on_missing_and_failed_tool(self) -> None:
        miss = set_night_light(True, temp_k=3900, base_dir=self.base, runner=lambda c: (127, f"{c[0]}: not found"))
        self.assertFalse(miss["ok"])
        self.assertFalse(miss["mutated"])
        self.assertFalse(miss["applied"])
        self.assertTrue(miss["preference_saved"])
        self.assertEqual(miss["tool"], "preference")
        self.assertIn("Next step:", miss["message"])

        fail = set_night_light(
            True,
            temp_k=3900,
            base_dir=self.base,
            runner=lambda c: (1, "gamma protocol unsupported") if c[0] == "wlsunset" else (127, "not found"),
        )
        self.assertFalse(fail["ok"])
        self.assertFalse(fail["applied"])
        self.assertTrue(fail["preference_saved"])
        self.assertEqual(fail["tool"], "wlsunset")
        self.assertIn("Next step:", fail["message"])

        off_miss = set_night_light(False, base_dir=self.base, runner=lambda c: (127, f"{c[0]}: not found"))
        self.assertFalse(off_miss["ok"])
        self.assertTrue(off_miss["preference_saved"])
        self.assertIn("Next step:", off_miss["message"])

    def test_02_night_light_wlsunset_detached_launch(self) -> None:
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 42424

        with (
            patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False),
            patch("sios.core.everyday_tasks.find_tool", side_effect=lambda n: "/usr/bin/wlsunset" if n == "wlsunset" else None),
            patch("sios.core.everyday_tasks.subprocess.Popen", return_value=fake_proc) as popen_mock,
            patch("sios.core.everyday_tasks.time.sleep", return_value=None),
        ):
            res = set_night_light(True, temp_k=4100, base_dir=self.base)
            self.assertTrue(res["ok"])
            self.assertTrue(res["applied"])
            self.assertEqual(res["tool"], "wlsunset")
            popen_mock.assert_called_once()
            argv = popen_mock.call_args.args[0]
            self.assertEqual(argv, ["wlsunset", "-t", "4100", "-T", "4101"])

    def test_03_power_profile_honest_without_daemon(self) -> None:
        miss = set_power_profile("power-saver", base_dir=self.base, runner=lambda c: (127, "powerprofilesctl: not found"))
        self.assertFalse(miss["ok"])
        self.assertFalse(miss["mutated"])
        self.assertFalse(miss["applied"])
        self.assertTrue(miss["preference_saved"])
        self.assertIn("Next step:", miss["message"])

        err = set_power_profile("power-saver", base_dir=self.base, runner=lambda c: (1, "D-Bus service unavailable"))
        self.assertFalse(err["ok"])
        self.assertFalse(err["applied"])
        self.assertTrue(err["preference_saved"])
        self.assertIn("Next step:", err["message"])

        ok = set_power_profile("balanced", base_dir=self.base, runner=lambda c: (0, ""))
        self.assertTrue(ok["ok"])
        self.assertTrue(ok["applied"])

    def test_04_window_screenshot_never_silently_falls_back_to_fullscreen(self) -> None:
        called: list[list[str]] = []

        def only_fullscreen_tools(cmd: list[str]) -> tuple[int, str]:
            called.append(cmd)
            if cmd[0] in ("grim", "import"):
                return 0, ""
            return 127, f"{cmd[0]}: not found"

        res = take_screenshot(mode="window", base_dir=self.base, runner=only_fullscreen_tools)
        self.assertFalse(res["ok"])
        self.assertFalse(res["mutated"])
        self.assertFalse(res["applied"])
        self.assertEqual(res["path"], "")
        self.assertIn("Next step:", res["message"])
        self.assertFalse(any(c[0] in ("grim", "import") for c in called))

    def test_05_area_screenshot_never_invokes_blocking_import(self) -> None:
        called: list[list[str]] = []

        def fake_missing(cmd: list[str]) -> tuple[int, str]:
            called.append(cmd)
            return 127, f"{cmd[0]}: not found"

        res = take_screenshot(mode="area", base_dir=self.base, runner=fake_missing)
        self.assertFalse(res["ok"])
        self.assertFalse(any(c[0] == "import" for c in called))

    def test_06_tool_cache_and_fast_wayland_preflight(self) -> None:
        with patch("sios.core.everyday_controls.shutil.which", return_value="/usr/bin/fake-tool") as which_mock:
            self.assertEqual(find_tool("fake-tool"), "/usr/bin/fake-tool")
            self.assertEqual(find_tool("fake-tool"), "/usr/bin/fake-tool")
            self.assertEqual(which_mock.call_count, 1)

        with (
            patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False),
            patch("sios.core.everyday_controls.find_tool", return_value="/usr/bin/slurp"),
            patch("sios.core.everyday_controls.subprocess.run") as run_mock,
        ):
            t0 = time.monotonic()
            rc, out = default_run_cmd(["slurp"])
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertEqual(rc, 1)
            self.assertIn("no active Wayland display", out)
            self.assertLess(elapsed_ms, 50.0)
            run_mock.assert_not_called()

    def test_06b_timeout_returns_124_not_missing_tool(self) -> None:
        with (
            patch("sios.core.everyday_controls.find_tool", return_value="/usr/bin/powerprofilesctl"),
            patch("sios.core.everyday_controls.subprocess.run", side_effect=subprocess.TimeoutExpired("powerprofilesctl", 4.0)),
        ):
            rc, out = default_run_cmd(["powerprofilesctl", "set", "power-saver"])
            self.assertEqual(rc, 124)
            self.assertIn("timed out", out)

        res = set_power_profile("power-saver", base_dir=self.base, runner=lambda c: (124, "powerprofilesctl: timed out"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["tool"], "powerprofilesctl")
        self.assertNotIn("isn't installed", res["message"])
        self.assertIn("Next step:", res["message"])

    def test_07_iso_build_script_includes_tools_and_ondemand_diet(self) -> None:
        txt = (REPO_ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        for pkg in ("bluez", "cups-client", "slurp", "wlsunset", "power-profiles-daemon", "xdg-utils"):
            self.assertIn(pkg, txt, f"Missing ISO package: {pkg}")
        self.assertIn("dbus-org.bluez.service", txt)
        self.assertIn("power-profiles-daemon.service", txt)
        self.assertIn("/etc/systemd/system/systemd-user-sessions.service", txt)
        self.assertIn("bluetooth.target.wants/bluetooth.service", txt)


    def test_08_tool_cache_detects_newly_installed_tools(self) -> None:
        with (
            patch("sios.core.everyday_controls.shutil.which", side_effect=[None, "/usr/bin/later-tool"]) as which_mock,
            patch("sios.core.everyday_controls.time.monotonic", side_effect=[100.0, 101.0, 131.0, 131.0]),
        ):
            self.assertIsNone(find_tool("later-tool"))
            self.assertIsNone(find_tool("later-tool"))
            self.assertEqual(find_tool("later-tool"), "/usr/bin/later-tool")
            self.assertEqual(which_mock.call_count, 2)

    def test_09_connection_actions_keep_reasonable_timeouts(self) -> None:
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with (
            patch("sios.core.everyday_controls.find_tool", return_value="/usr/bin/tool"),
            patch("sios.core.everyday_controls.subprocess.run", return_value=done) as run_mock,
        ):
            default_run_cmd(["nmcli", "dev", "wifi", "connect", "StudioWiFi"])
            self.assertEqual(run_mock.call_args.kwargs["timeout"], 20.0)
            default_run_cmd(["bluetoothctl", "connect", "11:22:33:44:55:66"])
            self.assertEqual(run_mock.call_args.kwargs["timeout"], 15.0)
            default_run_cmd(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
            self.assertEqual(run_mock.call_args.kwargs["timeout"], 1.5)

if __name__ == "__main__":
    unittest.main()
