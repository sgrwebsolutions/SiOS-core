"""Onboarding gaps: Wi-Fi join, first-boot autostart, glass memory budget."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from sios.first_boot import should_run_first_boot
from sios.wifi import join_wifi, scan_wifi


class FakeNM:
    def __init__(self, scan: str = "", connect_codes: list[int] | None = None, stderr: str = "") -> None:
        self.scan = scan
        self.connect_codes = list(connect_codes or [0])
        self.stderr = stderr
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        self.inputs.append(kwargs.get("input"))
        if "list" in args:
            return subprocess.CompletedProcess(args, 0, self.scan, "")
        code = self.connect_codes.pop(0) if self.connect_codes else 1
        return subprocess.CompletedProcess(args, code, "", self.stderr if code else "")


class TestWifiJoin(unittest.TestCase):
    def test_scan_dedupes_and_sorts(self) -> None:
        nm = FakeNM(scan="Cafe:WPA2:40\nHome:WPA2 WPA3:80\nHome:WPA2:20\n:WPA2:10\n")
        nets = scan_wifi(runner=nm)
        self.assertEqual([n.ssid for n in nets], ["Home", "Cafe"])
        self.assertEqual(nets[0].signal, 80)

    def test_password_not_in_argv_or_result(self) -> None:
        nm = FakeNM(connect_codes=[0])
        secret = "correct horse"
        res = join_wifi("Home", secret, security="WPA2", runner=nm)
        self.assertTrue(res.ok)
        joined = " ".join(nm.calls[0])
        self.assertNotIn(secret, joined)
        self.assertIn("--ask", nm.calls[0])
        self.assertEqual(nm.inputs[0], secret + "\n")
        self.assertNotIn(secret, res.message)

    def test_retry_then_plain_error(self) -> None:
        nm = FakeNM(connect_codes=[1, 1], stderr="Secrets were required, but not provided")
        res = join_wifi("Home", "bad", security="WPA2", retries=2, runner=nm)
        self.assertFalse(res.ok)
        self.assertEqual(len(nm.calls), 2)
        self.assertIn("password", res.message.lower())
        self.assertNotIn("bad", res.message)

    def test_hidden_ssid(self) -> None:
        nm = FakeNM(connect_codes=[0])
        res = join_wifi("HiddenNet", "pw", hidden=True, security="WPA3", runner=nm)
        self.assertTrue(res.ok)
        self.assertIn("hidden", nm.calls[0])
        self.assertIn("yes", nm.calls[0])


class TestGlassLite(unittest.TestCase):
    def test_lite_loads_one_frame(self) -> None:
        os.environ["SIOS_GLASS_LITE"] = "1"
        from sios.ui import glasswidget

        glasswidget.release_frame_cache()
        files = glasswidget.frame_files("home")
        self.assertGreater(len(files), 1)
        loaded = glasswidget._cached_pixbufs("home", files)
        self.assertEqual(len(loaded), 1)
        os.environ.pop("SIOS_GLASS_LITE", None)
        glasswidget.release_frame_cache()


class TestFirstBootMarker(unittest.TestCase):
    def test_fresh_home_needs_setup(self) -> None:
        old = os.environ.get("SIOS_HOME")
        with tempfile.TemporaryDirectory() as td:
            os.environ["SIOS_HOME"] = td
            try:
                self.assertTrue(should_run_first_boot())
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old


if __name__ == "__main__":
    unittest.main()
