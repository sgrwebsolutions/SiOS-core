"""Tests verifying Upgrade 70 ISO proof script probes and ADR 0146 record."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestIsoU70Proof(unittest.TestCase):
    def test_qemu_iso_proof_contains_u67_to_u69_probes(self) -> None:
        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        self.assertTrue(qemu_py.is_file(), f"Missing {qemu_py}")
        src = qemu_py.read_text(encoding="utf-8")

        # Verify Python 3.10 AST compatibility
        ast.parse(src, feature_version=(3, 10))

        required_markers = (
            "'resume', '--json'",
            "'catchup', 'status', '--json'",
            "'privacy-receipt', '--verify', '--json'",
            "'want', 'play Cyberpunk', '--json'",
            "continuity_ok",
            "catchup_preview_only",
            "catchup_ok",
            "privacy_receipt_digest_len",
            "privacy_receipt_valid",
            "privacy_receipt_ok",
            "app_goal_tier",
            "app_goal_fit",
            "app_goal_on_demand",
            "app_goal_ok",
        )
        for marker in required_markers:
            self.assertIn(marker, src, f"Missing U67-U69 probe marker {marker!r} in {qemu_py.name}")

        proc = subprocess.run(
            [sys.executable, str(qemu_py), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_adr_0146_records_iso_sha256_and_u67_to_u69_live_proof(self) -> None:
        adr = ROOT / "docs/adr/0146-stage5-iso-and-qemu-proof-u70.md"
        self.assertTrue(adr.is_file(), f"Missing {adr}")
        text = adr.read_text(encoding="utf-8")
        for expected in (
            "4afa12c32ec0083d9e983a7f2109dc802c101eb52b2167b5f26d27089081a196",
            "1,170,739,200",
            "31fef8e",
            "installed_desktop_u70.png",
            "590",
            "rewind_sources: 25",
            "continuity_ok: true",
            "catchup_ok: true",
            "privacy_receipt_ok: true",
            "app_goal_ok: true",
        ):
            self.assertIn(expected, text, f"ADR 0146 missing expected proof detail: {expected!r}")


if __name__ == "__main__":
    unittest.main()
