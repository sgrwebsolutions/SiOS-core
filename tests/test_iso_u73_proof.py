"""Tests verifying Upgrade 73 ISO proof script probes and ADR 0149 record."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestIsoU73Proof(unittest.TestCase):
    def test_qemu_iso_proof_contains_u71_to_u72_probes(self) -> None:
        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        self.assertTrue(qemu_py.is_file(), f"Missing {qemu_py}")
        src = qemu_py.read_text(encoding="utf-8")

        # Verify Python 3.10 AST compatibility
        ast.parse(src, feature_version=(3, 10))

        required_markers = (
            "'model-fit', 'status', '--json'",
            "'model-fit', 'bundle', '--json'",
            "'migrate', 'status', '--json'",
            "model_fit_tier",
            "model_fit_recommended",
            "model_fit_glitch_free",
            "model_fit_ok",
            "model_bundle_digest_len",
            "model_bundle_secrets_excluded",
            "model_bundle_ok",
            "migrate_optional",
            "migrate_source_readonly",
            "migrate_status_ok",
        )
        for marker in required_markers:
            self.assertIn(marker, src, f"Missing U71-U72 probe marker {marker!r} in {qemu_py.name}")

        proc = subprocess.run(
            [sys.executable, str(qemu_py), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_adr_0149_records_iso_sha256_and_u71_to_u72_live_proof(self) -> None:
        adr = ROOT / "docs/adr/0149-stage5-iso-and-qemu-proof-u73.md"
        self.assertTrue(adr.is_file(), f"Missing {adr}")
        text = adr.read_text(encoding="utf-8")
        for expected in (
            "806e9ca07fac0b8d4274e93cc61a7ba5cd740bd8960b6a636f76bc0bc03541a3",
            "1,170,776,064",
            "164d1c4",
            "installed_desktop_u73.png",
            "592",
            "rewind_sources: 27",
            "model_fit_ok: true",
            "model_bundle_ok: true",
            "migrate_status_ok: true",
        ):
            self.assertIn(expected, text, f"ADR 0149 missing expected proof detail: {expected!r}")


if __name__ == "__main__":
    unittest.main()
