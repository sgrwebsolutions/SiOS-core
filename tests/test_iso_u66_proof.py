"""Tests verifying Upgrade 66 ISO proof script probes and ADR 0142 record."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestIsoU66Proof(unittest.TestCase):
    def test_qemu_iso_proof_contains_u59_to_u65_probes(self) -> None:
        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        self.assertTrue(qemu_py.is_file(), f"Missing {qemu_py}")
        src = qemu_py.read_text(encoding="utf-8")

        # Verify Python 3.10 AST compatibility
        ast.parse(src, feature_version=(3, 10))

        required_markers = (
            "from sios.core import human_errors",
            "'undo', '--json'",
            "'preflight', '--json'",
            "'mode', 'status', '--json'",
            "'open-any', 'vlc-setup.exe', '--json'",
            "human_errors.translate_error(FileNotFoundError('essay.txt'))",
            "undo_ok",
            "preflight_ok",
            "preflight_pillars",
            "mode_status_ok",
            "open_any_vlc_native_ok",
            "human_error_ok",
        )
        for marker in required_markers:
            self.assertIn(marker, src, f"Missing U59-U65 probe marker {marker!r} in {qemu_py.name}")

        proc = subprocess.run(
            [sys.executable, str(qemu_py), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_adr_0142_records_iso_sha256_and_u59_to_u65_live_proof(self) -> None:
        adr = ROOT / "docs/adr/0142-stage5-iso-and-qemu-proof-u66.md"
        self.assertTrue(adr.is_file(), f"Missing {adr}")
        text = adr.read_text(encoding="utf-8")
        for expected in (
            "ec762bfd1107f9a0dfebe4b67ab0286b8d47dbf48d6710491dd6f44cd7336762",
            "1,170,710,528",
            "24c136a",
            "installed_desktop_u66.png",
            "587",
            "rewind_sources: 22",
            "undo_ok: true",
            "preflight_ok: true",
            "mode_status_ok: true",
            "open_any_vlc_native_ok: true",
            "human_error_ok: true",
        ):
            self.assertIn(expected, text, f"ADR 0142 missing expected proof detail: {expected!r}")


if __name__ == "__main__":
    unittest.main()
