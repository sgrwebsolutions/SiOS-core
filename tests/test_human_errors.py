"""Tests for Upgrade 61 (ADR 0137): Zero-Jargon Error Translator & Automatic Next-Step Recovery."""

from __future__ import annotations

import ast
import errno
import json
import os
import socket
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.human_errors import (
    FRIENDLY_ERRORS_FILENAME,
    MAX_FRIENDLY_ERRORS,
    get_recent_friendly_errors,
    record_friendly_error,
    scrub_error_text,
    translate_error,
)
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.self_repair import diagnose_self_repair
from sios.ui.web_shell import _enrich_json_error


class HumanErrorsTest(unittest.TestCase):
    def test_all_fifteen_plus_categories_return_plain_english(self) -> None:
        cases: list[tuple[str, object, str]] = [
            ("file_not_found", FileNotFoundError(errno.ENOENT, "No such file or directory", "/home/alex/essay.docx"), "file_recovery"),
            ("permission_denied", PermissionError(errno.EACCES, "Permission denied", "/etc/hosts"), "self_repair"),
            ("disk_full", OSError(errno.ENOSPC, "No space left on device"), "storage_cleanup"),
            ("offline_network", socket.gaierror("Temporary failure in name resolution"), "live_explainer"),
            ("timeout", TimeoutError("Operation timed out after 15s"), "live_explainer"),
            ("secret_file_blocked", ValueError("Blocked sensitive credential filename: passwords.txt"), "privacy_receipt"),
            ("ssrf_blocked", ValueError("Blocked local/internal SSRF target: localtest.me"), "trust_center"),
            ("approval_required", RuntimeError("Missing confirm_token (403 forbidden)"), "rewind_timeline"),
            ("corrupt_settings", json.JSONDecodeError("Expecting value", "{bad", 1), "self_repair"),
            ("missing_app_or_command", RuntimeError("ffmpeg: command not found"), "app_concierge"),
            ("local_ai_unavailable", ConnectionError("Ollama offline at 127.0.0.1:11434"), "local_ai_advisor"),
            ("port_in_use", OSError(errno.EADDRINUSE, "Address already in use"), "self_repair"),
            ("read_only_filesystem", OSError(errno.EROFS, "Read-only file system"), "personal_backup"),
            ("invalid_input", ValueError("Path traversal outside allowed folder"), "human_finder"),
            ("unexpected_error", RuntimeError("Totally unusual mystery glitch"), "self_repair"),
        ]
        for expected_code, err_obj, expected_cap in cases:
            with self.subTest(category=expected_code):
                res = translate_error(err_obj)
                self.assertEqual(res["code"], expected_code)
                self.assertTrue(res["human_message"])
                self.assertTrue(res["why_it_happened"])
                self.assertTrue(res["recoverable"])
                self.assertNotIn("Traceback", res["human_message"])
                self.assertNotIn("Errno", res["human_message"])
                caps = [a["capability"] for a in res["suggested_actions"]]
                self.assertIn(expected_cap, caps)

    def test_secret_scrubbing_and_journal_permissions_and_cap(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dirty_msg = (
                "Traceback (most recent call last):\n"
                '  File "/home/alex/app.py", line 42, in run\n'
                "RuntimeError: failed with sk-live1234567890abcdef "
                "ghp_1234567890abcdef123456 Bearer secret_jwt_token_999 "
                "password=MySuperSecret99 /home/alex/Documents/passwords.txt"
            )
            cleaned = scrub_error_text(dirty_msg)
            for secret in (
                "sk-live1234567890abcdef",
                "ghp_1234567890abcdef123456",
                "secret_jwt_token_999",
                "MySuperSecret99",
                "Traceback",
                "/home/alex/Documents/passwords.txt",
            ):
                self.assertNotIn(secret, cleaned)

            # Write 25 entries to verify 20-entry cap and 0o600 permissions
            for i in range(MAX_FRIENDLY_ERRORS + 5):
                record_friendly_error(
                    RuntimeError(f"boom {i} sk-secretkey999999999 password=TopSecret{i}"),
                    context=f"step_{i} Bearer tok_{i}_abcdef",
                    source="unit_test",
                    sios_home=base,
                )

            journal_path = base / FRIENDLY_ERRORS_FILENAME
            self.assertTrue(journal_path.is_file())
            mode = stat.S_IMODE(journal_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            raw_text = journal_path.read_text(encoding="utf-8")
            self.assertNotIn("sk-secretkey999999999", raw_text)
            self.assertNotIn("TopSecret", raw_text)
            self.assertNotIn("tok_0_abcdef", raw_text)

            recent = get_recent_friendly_errors(limit=MAX_FRIENDLY_ERRORS + 5, sios_home=base)
            self.assertEqual(len(recent), MAX_FRIENDLY_ERRORS)
            self.assertIn("step_24", recent[0]["context"])

    def test_self_repair_and_chat_router_surface_recent_friendly_errors(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            record_friendly_error(
                FileNotFoundError(errno.ENOENT, "No such file", "/home/alex/essay.txt"),
                context="open_essay",
                source="files",
                sios_home=base,
            )
            diag = diagnose_self_repair(sios_home=base)
            self.assertTrue(diag["ok"])
            self.assertEqual(diag["recent_error_count"], 1)
            self.assertEqual(diag["recent_friendly_errors"][0]["code"], "file_not_found")
            self.assertTrue(diag["recovery_suggestions"])
            self.assertIn("Recent hiccup", diag["plain_summary"])

            routed = route_chat_message("what went wrong?", base_dir=base)
            self.assertTrue(routed.handled)
            self.assertEqual(routed.intent, "self_repair_diagnose")
            self.assertIn("Recent hiccup", routed.reply)

            routed2 = route_chat_message("something broke", base_dir=base)
            self.assertTrue(routed2.handled)
            self.assertEqual(routed2.intent, "self_repair_diagnose")

    def test_human_orchestrator_recovers_gracefully_from_capability_exception(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch(
                "sios.core.human_orchestrator._run_readonly_capability",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                res = run_orchestrated_request(
                    "check my pc health",
                    execute_readonly=True,
                    sios_home=base,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["steps"][0]["status"], "recovered_error")
            self.assertIn("free space", res["steps"][0]["summary"].lower())
            self.assertEqual(res["steps"][0]["data"]["friendly_error"]["code"], "disk_full")
            recent = get_recent_friendly_errors(limit=3, sios_home=base)
            self.assertEqual(recent[0]["code"], "disk_full")

    def test_web_shell_enrich_json_error_is_additive_only(self) -> None:
        ok_payload = {"ok": True, "items": [1, 2]}
        self.assertIs(_enrich_json_error(200, ok_payload), ok_payload)

        err_payload = {"ok": False, "error": "invalid_action"}
        enriched = _enrich_json_error(400, err_payload)
        self.assertEqual(enriched["ok"], False)
        self.assertEqual(enriched["error"], "invalid_action")
        self.assertIn("human_message", enriched)
        self.assertIn("suggested_action", enriched)
        self.assertNotIn("human_message", err_payload)

        unauth = _enrich_json_error(403, {"ok": False, "error": "forbidden"})
        self.assertEqual(unauth["error"], "forbidden")
        self.assertIn("confirmation", unauth["human_message"].lower())

    def test_cli_exception_handler_and_import_speed(self) -> None:
        from sios.cli import _handle_cli_exception

        buf: list[str] = []
        with mock.patch("sios.cli._print", side_effect=buf.append):
            rc = _handle_cli_exception(
                FileNotFoundError(errno.ENOENT, "No such file", "/home/alex/notes.txt"),
                as_json=True,
                command="find",
            )
        self.assertEqual(rc, 1)
        parsed = json.loads("\n".join(buf))
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["error"], "file_not_found")
        self.assertIn("human_message", parsed)
        self.assertIn("suggested_action", parsed)

        # Verify CLI import median <= 45 ms
        times_ms: list[float] = []
        for _ in range(5):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
                ],
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
            )
            times_ms.append(float(proc.stdout.strip()))
        median_ms = sorted(times_ms)[len(times_ms) // 2]
        self.assertLessEqual(median_ms, 45.0, f"import sios.cli median {median_ms:.2f}ms > 45ms")

    def test_human_errors_module_ast_and_function_length(self) -> None:
        src_path = Path(__file__).resolve().parents[1] / "src" / "sios" / "core" / "human_errors.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(length, 250, f"{node.name} is {length} lines (>250)")


if __name__ == "__main__":
    unittest.main()
