"""Regression tests for Stage-5 ISO packaging & QEMU install proof (ADR 0123)."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import unittest
from pathlib import Path

from sios.security.priv_helper import ALLOWED_OPS, PASSWORD_REQUIRED_OPS

ROOT = Path(__file__).resolve().parents[1]


class TestISOPackagingAndQEMUProofU49(unittest.TestCase):
    def test_build_iso_helper_matches_allowed_ops(self) -> None:
        script = (ROOT / "scripts/build_iso.sh").read_text(encoding="utf-8")
        self.assertIn("/usr/local/libexec/sios-priv-helper", script)
        for op in sorted(ALLOWED_OPS):
            self.assertRegex(
                script,
                rf"(?m)^\s*{re.escape(op)}\)$",
                f"scripts/build_iso.sh sios-priv-helper is missing allowlisted op: {op}",
            )
        # Sensitive ops must NEVER be granted NOPASSWD in sudoers
        nopasswd_lines = [
            line for line in script.splitlines() if "NOPASSWD:" in line
        ]
        self.assertTrue(nopasswd_lines, "Expected narrow NOPASSWD sudoers line")
        for op in sorted(PASSWORD_REQUIRED_OPS):
            for line in nopasswd_lines:
                self.assertNotIn(
                    f"sios-priv-helper {op}",
                    line,
                    f"Password-required op {op} must not appear in NOPASSWD sudoers",
                )
        # Live-ISO-only guard on install-disk
        self.assertIn("/etc/sios-live-iso", script)
        self.assertIn("install-disk is only allowed when booted on the live ISO", script)

    def test_qemu_iso_proof_defaults_and_feature_checks(self) -> None:
        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        src = qemu_py.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(qemu_py), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(
                    node.end_lineno - node.lineno + 1,
                    250,
                    f"{qemu_py.name}:{node.name} exceeds 250 lines",
                )
        self.assertIn('default="50G"', src)
        self.assertIn("console=tty0 console=ttyS0,115200n8", src)
        for marker in (
            "verify_protected_core",
            "VALID_REWIND_SOURCES",
            "apps-ready",
            "app-plan",
            "checkup",
            "chain",
        ):
            self.assertIn(marker, src)

        proc = subprocess.run(
            [sys.executable, str(qemu_py), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--disk", proc.stdout)
        self.assertIn("50G", proc.stdout)

    def test_adr_0123_exists_and_records_proof(self) -> None:
        adr = ROOT / "docs/adr/0123-upgrade49-fresh-iso-qemu-install-proof.md"
        self.assertTrue(adr.is_file(), "ADR 0123 missing")
        text = adr.read_text(encoding="utf-8")
        self.assertIn("9a34966554c67a4b82c32ccabc8693b8b7a1e1c239f7e170ef0fae9958dd3532", text)
        self.assertIn("verify_protected_core", text)
        self.assertIn("14", text)


if __name__ == "__main__":
    unittest.main()
