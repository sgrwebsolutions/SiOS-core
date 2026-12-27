"""Regression guard for post-Audit-5 ISO build & QEMU live proof (ADR 0134)."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestIsoAudit5Proof(unittest.TestCase):
    def test_qemu_iso_proof_contains_audit5_live_probes_and_ast_invariants(self) -> None:
        qemu_py = ROOT / "tools/e2e/qemu_iso_proof.py"
        src = qemu_py.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(qemu_py), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = node.end_lineno - node.lineno + 1
                self.assertLessEqual(
                    span,
                    250,
                    f"{qemu_py.name}:{node.name} is {span} lines (> 250)",
                )

        required_markers = (
            "kidnet-clear",
            "kidnet-apply",
            "live_firewall_unauth_rejected",
            "validate_safe_url",
            "http://localtest.me/",
            "is_secret_path",
            "passwords.txt",
            "why is my laptop so slow lately",
            "I deleted my essay by accident, get it back",
            "BreathShellServer",
            "sios-token",
            "sios_session=",
            "ssrf_localtest_blocked",
            "secret_passwords_blocked",
            "nlu_slow_laptop_ok",
            "nlu_deleted_essay_ok",
            "web_get_no_token_leak",
            "web_get_no_session_cookie",
        )
        for marker in required_markers:
            self.assertIn(marker, src, f"Missing Audit 5 probe marker {marker!r} in {qemu_py.name}")

        proc = subprocess.run(
            [sys.executable, str(qemu_py), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_adr_0134_records_iso_sha256_and_audit5_live_proof(self) -> None:
        adr = ROOT / "docs/adr/0134-post-audit5-iso-and-qemu-proof.md"
        self.assertTrue(adr.is_file(), f"Missing {adr}")
        text = adr.read_text(encoding="utf-8")
        for expected in (
            "0cb71a5d5731a839a5300274005b79e3e806286e0de4fc98d221347119666817",
            "1,170,669,568",
            "7a5039e",
            "live_firewall_unauth_rejected: true",
            "installed_desktop_audit5.png",
            "583",
            "localtest.me",
            "passwords.txt",
            "why is my laptop so slow lately",
            "I deleted my essay by accident, get it back",
            "web_get_no_token_leak: true",
            "web_get_no_session_cookie: true",
        ):
            self.assertIn(expected, text, f"ADR 0134 missing expected proof detail: {expected!r}")


if __name__ == "__main__":
    unittest.main()
