"""Unit tests for Stage 7 Milestone 2: Any App From a Double-Click (ADR 0024)."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from sios.opener.detect import detect
from sios.opener.handlers import (
    detect_winetricks_deps,
    double_click_open,
    handle_appimage,
)
from sios.opener.xdg import SIOS_OPEN_MIME_TYPES, install_xdg_associations


class DoubleClickStage7Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp.name
        self.work = Path(self._tmp.name) / "files"
        self.work.mkdir()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_xdg_install_registers_all_mime_types(self) -> None:
        apps = Path(self._tmp.name) / "apps"
        cfg = Path(self._tmp.name) / "cfg"
        info = install_xdg_associations(applications_dir=apps, config_dir=cfg)
        desktop = Path(info["desktop_file"])
        mimeapps = Path(info["mimeapps_file"])
        self.assertTrue(desktop.is_file())
        self.assertTrue(mimeapps.is_file())
        content = mimeapps.read_text(encoding="utf-8")
        for mt in SIOS_OPEN_MIME_TYPES:
            self.assertIn(f"{mt}=sios-open.desktop", content)

    def test_winetricks_dependency_detection_from_pe_bytes(self) -> None:
        exe = self.work / "MyTool.exe"
        exe.write_bytes(b"MZ" + b"\x00" * 64 + b"VCRUNTIME140.dll mscoree.dll d3dx9_43.dll")
        deps = detect_winetricks_deps(exe)
        self.assertIn("vcrun2019", deps)
        self.assertIn("dotnet48", deps)
        self.assertIn("d3dx9", deps)

    def test_exe_uses_per_app_wine_prefix_and_keeps_manual_hint(self) -> None:
        exe = self.work / "CustomUtility.exe"
        exe.write_bytes(b"MZ" + b"\x00" * 128 + b"vcruntime140.dll")
        res = double_click_open(str(exe), confirm=lambda _q: True, simulate=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.strategy, "wine_prefix")
        self.assertIn("wine-prefixes/customutility", res.wine_prefix)
        self.assertIn("vcrun2019", res.winetricks_deps)
        self.assertIn("WINEPREFIX=", res.manual_hint)

    def test_exe_prefers_linux_native_equivalent_first(self) -> None:
        exe = self.work / "Notepad++.exe"
        exe.write_bytes(b"MZ" + b"\x00" * 64)
        res = double_click_open(str(exe), confirm=lambda _q: True, simulate=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.strategy, "linux_native_equivalent")
        self.assertTrue(res.alternatives)

    def test_appimage_sets_executable_bit(self) -> None:
        ai = self.work / "Sample.AppImage"
        ai.write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x02\x00" + b"\x00" * 32)
        ai.chmod(0o644)
        t = detect(str(ai))
        self.assertEqual(t.kind, "appimage")
        res = handle_appimage(t, simulate=True)
        self.assertTrue(res.ok)
        self.assertTrue(bool(ai.stat().st_mode & stat.S_IXUSR))

    def test_deb_rpm_flatpakref_handlers(self) -> None:
        for name, magic, expected_strat in [
            ("pkg.deb", b"!<arch>\ndebian-binary", "apt_deb"),
            ("pkg.rpm", b"\xed\xab\xee\xdb" + b"\x00" * 16, "rpm_convert"),
            ("app.flatpakref", b"[Flatpak Ref]\nName=org.example.App\n", "flatpak_ref"),
        ]:
            p = self.work / name
            p.write_bytes(magic)
            res = double_click_open(str(p), confirm=lambda _q: True, simulate=True)
            self.assertTrue(res.ok, name)
            self.assertEqual(res.strategy, expected_strat)

    def test_dmg_honest_explanation_and_alternative(self) -> None:
        dmg = self.work / "Photoshop.dmg"
        dmg.write_bytes(b"koly" + b"\x00" * 64)
        res = double_click_open(str(dmg), simulate=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.strategy, "macos_honest_alternative")
        self.assertIn("macOS", res.reply)

    def test_apk_waydroid_and_jar_handlers(self) -> None:
        apk = self.work / "Game.apk"
        apk.write_bytes(b"PK\x03\x04" + b"\x00" * 32)
        res_apk = double_click_open(str(apk), confirm=lambda _q: True, simulate=True)
        self.assertTrue(res_apk.ok)
        self.assertEqual(res_apk.kind, "android_apk")
        self.assertIn("Waydroid", res_apk.reply)

        jar = self.work / "Tool.jar"
        jar.write_bytes(b"PK\x03\x04" + b"\x00" * 32)
        res_jar = double_click_open(str(jar), simulate=True)
        self.assertTrue(res_jar.ok)
        self.assertEqual(res_jar.kind, "java_jar")
        self.assertEqual(res_jar.strategy, "java_jar")

    def test_unknown_file_delegates_to_goal_engine(self) -> None:
        unk = self.work / "mystery.xyz123"
        unk.write_bytes(b"\x00\x01\x02\xff\xfe\xfdMYSTERY")
        res = double_click_open(str(unk), simulate=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.strategy, "goal_engine_fallback")


if __name__ == "__main__":
    unittest.main()
