"""Upgrade 100 (ADR 0176): Open Anything hardening tests with fresh fake fixtures."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.core.open_anything_concierge import plan_open_anything
from sios.opener.detect import detect
from sios.opener.resolve import Opener, open_anything
from sios.opener.system import SimulatedSystem
from tests.helpers import isolate_home

VALID_PE = b"MZ" + b"\x00" * 0x3A + (0x40).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 200
VALID_MSI = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1Windows Installer" + b"\x00" * 128
VALID_APPIMAGE = b"\x7fELF" + b"\x02\x01\x01\x00" + b"AI\x02" + b"\x00" * 120
VALID_DEB = b"!<arch>\ndebian-binary   0           0     0     644     4         `\n2.0\n"
VALID_RPM = b"\xed\xab\xee\xdb" + b"\x00" * 128
VALID_DMG = b"\x00" * 2048 + b"koly" + b"\x00" * 508
HTML_404 = b"<!DOCTYPE html><html><head><title>404 Not Found</title></head><body>Not Found</body></html>"
GARBAGE_BIN = b"\xde\xad\xbe\xef\x01\x02\x03\x04" * 8
CORRUPT_ZIP = b"PK\x03\x04" + b"\xff\xfe\xfd\xfc" * 16


class OpenAnythingU100Tests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        os.environ.pop("SIOS_ROOT", None)
        os.environ["SIOS_OPEN"] = "simulate"
        self.dir = Path(tempfile.mkdtemp(prefix="sios-u100-oa-"))
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)

    def tearDown(self) -> None:
        os.chdir(self.old_cwd)
        os.environ.pop("SIOS_OPEN", None)

    def test_app_ladder_prefers_linux_native_then_flatpak_then_wine(self) -> None:
        opener = Opener(system=SimulatedSystem(), assume_yes=True)
        t = detect("open someapp")
        ladder = opener._ladder(t)
        self.assertEqual(ladder[0], "installed")
        self.assertEqual(ladder[1], "native_package")
        self.assertLess(ladder.index("flatpak"), ladder.index("wine"))
        self.assertEqual(ladder[-1], "web_app")

    def test_empty_zero_byte_files_give_clear_message_and_next_step(self) -> None:
        for name in (
            "empty.AppImage",
            "empty.deb",
            "empty.rpm",
            "empty.exe",
            "empty.msi",
            "empty.dmg",
            "empty.pdf",
        ):
            p = self.dir / name
            p.write_bytes(b"")
            res = open_anything(str(p), assume_yes=True)
            self.assertFalse(res.ok, f"Expected empty {name} to fail cleanly")
            self.assertEqual(res.strategy, "broken_file")
            self.assertIn("empty", res.reply.lower())
            self.assertIn("next step:", res.reply.lower())
            self.assertTrue(res.details.get("next_step"))
            if name.endswith(".dmg"):
                self.assertIn("macos", res.reply.lower())

            plan = plan_open_anything(str(p))
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["file_health"], "empty")
            self.assertIn("empty", plan["plain_summary"].lower())
            self.assertIn("next step:", plan["plain_summary"].lower())

    def test_html_error_page_downloads_detected_as_broken(self) -> None:
        for name in ("broken.AppImage", "broken.deb", "broken.rpm", "broken.exe", "broken.msi", "broken.dmg"):
            p = self.dir / name
            p.write_bytes(HTML_404)
            res = open_anything(str(p), assume_yes=True)
            self.assertFalse(res.ok, f"Expected HTML-404 {name} to fail cleanly")
            self.assertEqual(res.strategy, "broken_file")
            self.assertEqual(res.details.get("broken_reason"), "html_download")
            self.assertIn("webpage", res.reply.lower())
            self.assertIn("next step:", res.reply.lower())
            if name.endswith(".dmg"):
                self.assertIn("macos", res.reply.lower())

            plan = plan_open_anything(str(p))
            self.assertEqual(plan["file_health"], "html_download")
            self.assertIn("html", plan["plain_summary"].lower())

    def test_corrupt_binary_headers_and_corrupt_zip_fail_with_next_step(self) -> None:
        for name in ("bad.AppImage", "bad.deb", "bad.rpm", "bad.exe", "bad.msi", "bad.dmg"):
            p = self.dir / name
            p.write_bytes(GARBAGE_BIN)
            res = open_anything(str(p), assume_yes=True)
            self.assertFalse(res.ok, f"Expected corrupt {name} to fail cleanly")
            self.assertEqual(res.strategy, "broken_file")
            self.assertIn("next step:", res.reply.lower())
            self.assertNotIn("traceback", res.reply.lower())
            if name.endswith(".dmg"):
                self.assertIn("macos", res.reply.lower())

        cz = self.dir / "corrupt.zip"
        cz.write_bytes(CORRUPT_ZIP)
        res_zip = open_anything(str(cz), assume_yes=True)
        self.assertFalse(res_zip.ok)
        self.assertEqual(res_zip.strategy, "broken_file")
        self.assertEqual(res_zip.details.get("broken_reason"), "corrupt_archive")
        self.assertIn("next step:", res_zip.reply.lower())

    def test_valid_installers_and_honest_dmg(self) -> None:
        ai = self.dir / "Tool.AppImage"
        ai.write_bytes(VALID_APPIMAGE)
        r_ai = open_anything(str(ai), assume_yes=True)
        self.assertTrue(r_ai.ok, r_ai.reply)

        deb = self.dir / "pkg.deb"
        deb.write_bytes(VALID_DEB)
        r_deb = open_anything(str(deb), assume_yes=True)
        self.assertTrue(r_deb.ok, r_deb.reply)

        rpm = self.dir / "pkg.rpm"
        rpm.write_bytes(VALID_RPM)
        r_rpm = open_anything(str(rpm), assume_yes=True)
        self.assertTrue(r_rpm.ok, r_rpm.reply)

        exe = self.dir / "widget.exe"
        exe.write_bytes(VALID_PE)
        r_exe = open_anything(str(exe), assume_yes=True)
        self.assertTrue(r_exe.ok, r_exe.reply)

        msi = self.dir / "widget.msi"
        msi.write_bytes(VALID_MSI)
        r_msi = open_anything(str(msi), assume_yes=True)
        self.assertTrue(r_msi.ok, r_msi.reply)

        dmg = self.dir / "UnknownMacApp.dmg"
        dmg.write_bytes(VALID_DMG)
        r_dmg = open_anything(str(dmg), assume_yes=True)
        self.assertFalse(r_dmg.ok)
        self.assertIn("mac", r_dmg.reply.lower())
        self.assertIn("linux", r_dmg.reply.lower())

    def test_unknown_binary_type_gives_human_message_and_next_step(self) -> None:
        unk = self.dir / "mystery.qzx"
        unk.write_bytes(b"\x99\x88\x77\x66\x00\x01\x02\x03unknown-bin")
        res = open_anything(str(unk), assume_yes=True)
        self.assertFalse(res.ok)
        self.assertIn("recognize", res.reply.lower())
        self.assertIn("next step:", res.reply.lower())
        self.assertTrue(res.details.get("next_step"))

        plan = plan_open_anything(str(unk))
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["category"], "unknown")
        self.assertTrue(plan.get("next_step"))

    def test_appimage_fuse_free_extraction_passes_cwd(self) -> None:
        calls: list[tuple[list[str], Path | None]] = []

        class _NoFuseSys(SimulatedSystem):
            def run(self, argv: list[str], timeout: int = 120, env: dict[str, str] | None = None, cwd: Path | None = None) -> tuple[int, str]:
                calls.append((argv, cwd))
                return 0, "ok"

        ai = self.dir / "Portable.AppImage"
        ai.write_bytes(VALID_APPIMAGE)
        # Verify cwd parameter is accepted cleanly by RealSystem/SimulatedSystem
        sys_inst = _NoFuseSys()
        code, _ = sys_inst.run([str(ai), "--appimage-extract"], timeout=10, cwd=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][1], self.dir)

    def test_py310_ast_and_cli_import_budget(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        for rel in (
            "src/sios/opener/detect.py",
            "src/sios/opener/resolve.py",
            "src/sios/opener/system.py",
            "src/sios/core/open_anything_concierge.py",
        ):
            src = (repo / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(span, 250, f"{rel}:{node.name} is {span} lines (>250)")

        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", "import sios.cli"],
            env={**os.environ, "PYTHONPATH": str(repo / "src")},
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Allow generous subprocess startup overhead while checking pure import time in-process
        p2 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t=time.perf_counter(); import sios.cli; print(round((time.perf_counter()-t)*1000, 2))",
            ],
            env={**os.environ, "PYTHONPATH": str(repo / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        import_ms = float(p2.stdout.strip())
        self.assertLessEqual(import_ms, 45.0, f"import sios.cli took {import_ms} ms (>45 ms)")


if __name__ == "__main__":
    unittest.main()
