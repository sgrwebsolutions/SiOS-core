"""Comprehensive tests for Verifiable Privacy Proof Receipt & Optional Old-OS Importer (ADR 0109)."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.core.old_os_import import (
    IMPORT_SUBFOLDER_NAME,
    apply_old_os_import,
    preview_old_os_import,
    undo_old_os_import,
)
from sios.core.privacy_receipt import (
    export_privacy_receipt,
    generate_privacy_receipt,
    request_export_receipt,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {"Origin": f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-SiOS-Token"] = token
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(cond: str, ret: str, timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const deadline = Date.now() + {timeout_ms};"
        f"  (function poll() {{"
        f"    try {{ if ({cond}) return resolve({ret}); }} catch (e) {{}}"
        f"    if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));"
        f"    setTimeout(poll, 50);"
        f"  }})();"
        f"}})"
    )


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            snap[f"LINK:{rel}"] = os.readlink(p).encode("utf-8")
        elif p.is_file():
            snap[f"FILE:{rel}"] = p.read_bytes()
    return snap


class TestPrivacyReceiptCore(unittest.TestCase):
    def test_receipt_determinism_and_real_permission_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            strict_file = base / "state.json"
            strict_file.write_text('{"ok": true}\n', encoding="utf-8")
            os.chmod(strict_file, 0o600)

            r1 = generate_privacy_receipt(base_dir=base)
            r2 = generate_privacy_receipt(base_dir=base)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["telemetry_bytes_sent"], 0)
            self.assertEqual(r1["web_shell_bind_host"], "127.0.0.1")
            self.assertEqual(r1["ants_p2p"]["status"], "disabled")
            self.assertTrue(r1["protected_core_manifest"]["healthy"])
            self.assertEqual(r1["local_stores"]["loose_permission_count"], 0)
            self.assertEqual(r1["overall_status"], "PASS")
            # Deterministic SHA-256 across unchanged calls
            self.assertEqual(r1["receipt_sha256"], r2["receipt_sha256"])
            self.assertEqual(len(r1["receipt_sha256"]), 64)
            # 3-sentence plain-English summary
            self.assertGreaterEqual(r1["plain_english_summary"].count("."), 3)

            # Create a world-readable file -> must be flagged as WARN and change SHA-256
            loose_file = base / "loose_prefs.json"
            loose_file.write_text('{"theme": "calm"}\n', encoding="utf-8")
            os.chmod(loose_file, 0o644)

            r3 = generate_privacy_receipt(base_dir=base)
            self.assertEqual(r3["overall_status"], "WARN")
            self.assertEqual(r3["local_stores"]["loose_permission_count"], 1)
            self.assertIn("loose_prefs.json", r3["local_stores"]["loose_permission_files"])
            self.assertNotEqual(r3["receipt_sha256"], r1["receipt_sha256"])

            # Tighten to 0o600 -> back to PASS
            os.chmod(loose_file, 0o600)
            r4 = generate_privacy_receipt(base_dir=base)
            self.assertEqual(r4["local_stores"]["loose_permission_count"], 0)
            self.assertEqual(r4["overall_status"], "PASS")

    def test_two_step_export_into_documents_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)

            # Exporting without a token fails closed
            bad = export_privacy_receipt("", base_dir=base, home_dir=home)
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["blocked"])

            # Step 1 issues token
            step1 = request_export_receipt(base_dir=base, home_dir=home)
            self.assertTrue(step1["ok"])
            self.assertTrue(step1["needs_confirm"])
            tok = step1["confirm_token"]
            self.assertTrue(tok)

            # Step 2 writes clean receipt inside ~/Documents with 0o600
            step2 = export_privacy_receipt(tok, base_dir=base, home_dir=home)
            self.assertTrue(step2["ok"], step2)
            dest = Path(step2["exported_path"])
            self.assertTrue(dest.is_file())
            self.assertEqual(dest.parent.resolve(), (home / "Documents").resolve())
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            content = dest.read_text(encoding="utf-8")
            self.assertIn("SiOS Verifiable Privacy Proof Receipt", content)
            self.assertIn(step2["receipt_sha256"], content)

            # Replay of same token fails closed
            replay = export_privacy_receipt(tok, base_dir=base, home_dir=home)
            self.assertFalse(replay["ok"])
            self.assertTrue(replay["blocked"])

            # Collision-safe second export creates -2.txt
            s1b = request_export_receipt(base_dir=base, home_dir=home)
            s2b = export_privacy_receipt(s1b["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(s2b["ok"])
            self.assertNotEqual(s2b["exported_path"], step2["exported_path"])

            # Symlink Documents folder is refused
            home_sym = root / "home_sym"
            home_sym.mkdir()
            outside = root / "outside_dir"
            outside.mkdir()
            os.symlink(outside, home_sym / "Documents")
            refused = request_export_receipt(base_dir=base, home_dir=home_sym)
            self.assertFalse(refused["ok"])
            self.assertTrue(refused["blocked"])


class TestOldOsImportCore(unittest.TestCase):
    def _make_old_os_tree(self, root: Path) -> Path:
        old = root / "mounted_old_os" / "Users" / "Alex"
        (old / "Documents" / "Work").mkdir(parents=True)
        (old / "Pictures").mkdir(parents=True)
        (old / "AppData" / "Local").mkdir(parents=True)
        (old / ".ssh").mkdir(parents=True)

        (old / "Documents" / "notes.txt").write_text("ProjectAlpha notes", encoding="utf-8")
        (old / "Documents" / "Work" / "plan.md").write_text("# Plan", encoding="utf-8")
        (old / "Pictures" / "sunset.jpg").write_bytes(b"\xff\xd8\xff\xe0jpgdata")

        # Sensitive & hidden items that MUST be skipped
        (old / "NTUSER.DAT").write_bytes(b"registry-hive")
        (old / "AppData" / "Local" / "Login Data").write_bytes(b"passwords")
        (old / ".ssh" / "id_ed25519").write_text("PRIVATE KEY", encoding="utf-8")
        (old / "Documents" / ".env").write_text("SECRET=1", encoding="utf-8")
        (old / "Documents" / ".hidden_note.txt").write_text("hidden", encoding="utf-8")
        (old / "Documents" / "Cookies").write_text("cookie-jar", encoding="utf-8")
        (old / "Documents" / "Login Data").write_text("creds", encoding="utf-8")

        outside = root / "outside_secret.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        os.symlink(outside, old / "Documents" / "escape_link.txt")
        return old

    def test_refuses_system_roots_live_home_and_sensitive_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            for bad in ("/", "/etc", "/proc", "/sys", str(home), str(home.parent), "relative/path", ""):
                res = preview_old_os_import(bad, base_dir=base, home_dir=home)
                self.assertFalse(res["ok"], f"Should refuse {bad}: {res}")

            bad_cat = preview_old_os_import(
                self._make_old_os_tree(root),
                categories=["AppData"],
                base_dir=base,
                home_dir=home,
            )
            self.assertFalse(bad_cat["ok"])

    def test_preview_apply_collision_safe_and_full_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents" / IMPORT_SUBFOLDER_NAME).mkdir(parents=True)
            # Pre-existing file to verify collision-safe copy (never overwrites!)
            existing = home / "Documents" / IMPORT_SUBFOLDER_NAME / "notes.txt"
            existing.write_text("KEEP ME SAFE", encoding="utf-8")

            old = self._make_old_os_tree(root)
            before_old = _snapshot_tree(old)

            prev = preview_old_os_import(old, categories=["Documents", "Pictures"], base_dir=base, home_dir=home)
            self.assertTrue(prev["ok"], prev)
            self.assertTrue(prev["dry_run"])
            self.assertEqual(prev["total_files"], 3)
            self.assertIn("nothing has been copied yet", prev["summary"])
            skipped_paths = {s["path"] for s in prev["skipped"]}
            self.assertIn("NTUSER.DAT", skipped_paths)
            self.assertIn("AppData", skipped_paths)
            self.assertIn(".ssh", skipped_paths)
            self.assertIn("Documents/.env", skipped_paths)
            self.assertIn("Documents/.hidden_note.txt", skipped_paths)
            self.assertIn("Documents/Cookies", skipped_paths)
            self.assertIn("Documents/Login Data", skipped_paths)
            self.assertIn("Documents/escape_link.txt", skipped_paths)

            # Apply with token
            tok = prev["confirm_token"]
            applied = apply_old_os_import(tok, base_dir=base, home_dir=home)
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["copied_count"], 3)
            # Pre-existing file was NOT overwritten; collision-safe 'notes (2).txt' was created
            self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP ME SAFE")
            self.assertTrue((home / "Documents" / IMPORT_SUBFOLDER_NAME / "notes (2).txt").is_file())
            self.assertTrue((home / "Documents" / IMPORT_SUBFOLDER_NAME / "Work" / "plan.md").is_file())
            self.assertTrue((home / "Pictures" / IMPORT_SUBFOLDER_NAME / "sunset.jpg").is_file())
            # Old OS left 100% untouched
            self.assertEqual(_snapshot_tree(old), before_old)
            # History stored with 0o600
            hist_path = base / "old_os_import_history.json"
            self.assertEqual(hist_path.stat().st_mode & 0o777, 0o600)

            # Replaying single-use token fails closed
            replay = apply_old_os_import(tok, base_dir=base, home_dir=home)
            self.assertFalse(replay["ok"])
            self.assertTrue(replay["blocked"])

            # Undo removes ONLY the 3 newly copied files & empty created dirs, preserving pre-existing file
            undone = undo_old_os_import(applied["batch_id"], base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"], undone)
            self.assertEqual(undone["removed_count"], 3)
            self.assertTrue(existing.is_file())
            self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP ME SAFE")
            self.assertFalse((home / "Documents" / IMPORT_SUBFOLDER_NAME / "notes (2).txt").exists())
            self.assertFalse((home / "Documents" / IMPORT_SUBFOLDER_NAME / "Work").exists())
            self.assertFalse((home / "Pictures" / IMPORT_SUBFOLDER_NAME).exists())
            self.assertEqual(_snapshot_tree(old), before_old)


class TestPrivacyImportHTTPCLIAndChrome(unittest.TestCase):
    def test_http_auth_and_endpoints(self) -> None:
        from tests.helpers import fetch_session_token

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            old = root / "old_os" / "Users" / "Alex"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (old / "Documents").mkdir(parents=True)
            (old / "Documents" / "letter.txt").write_text("hello", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated POST must be 403
                st_unauth, _ = _http_json(host, port, "POST", "/api/privacy/receipt/export", body={})
                self.assertEqual(st_unauth, 403)

                tok = fetch_session_token(host, port)

                # GET /api/privacy/receipt
                st, rec = _http_json(host, port, "GET", "/api/privacy/receipt", token=tok)
                self.assertEqual(st, 200, rec)
                self.assertTrue(rec["ok"])
                self.assertEqual(rec["telemetry_bytes_sent"], 0)

                # Two-step POST /api/privacy/receipt/export
                st1, ex1 = _http_json(host, port, "POST", "/api/privacy/receipt/export", token=tok, body={})
                self.assertEqual(st1, 200, ex1)
                self.assertTrue(ex1["needs_confirm"])
                st2, ex2 = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/privacy/receipt/export",
                    token=tok,
                    body={"confirm_token": ex1["confirm_token"]},
                )
                self.assertEqual(st2, 200, ex2)
                self.assertTrue(Path(ex2["exported_path"]).is_file())

                # POST /api/import/preview -> /apply -> /undo
                st_p, prev = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/import/preview",
                    token=tok,
                    body={"source_root": str(old), "categories": ["Documents"]},
                )
                self.assertEqual(st_p, 200, prev)
                self.assertEqual(prev["total_files"], 1)

                st_a, app = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/import/apply",
                    token=tok,
                    body={"confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(st_a, 200, app)
                self.assertEqual(app["copied_count"], 1)

                st_u, und = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/import/undo",
                    token=tok,
                    body={"batch_id": app["batch_id"]},
                )
                self.assertEqual(st_u, 200, und)
                self.assertEqual(und["removed_count"], 1)
            finally:
                srv.stop()

    def test_cli_commands_and_import_speed(self) -> None:
        from sios.cli import main as cli_main

        def run_cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(argv)
            return rc, json.loads(buf.getvalue())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            old = root / "old_os" / "Users" / "Alex"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (old / "Documents").mkdir(parents=True)
            (old / "Documents" / "hello.txt").write_text("hi", encoding="utf-8")

            old_sios = os.environ.get("SIOS_HOME")
            old_home = os.environ.get("HOME")
            os.environ["SIOS_HOME"] = str(base)
            os.environ["HOME"] = str(home)
            try:
                rc, rec = run_cli(["privacy-receipt", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(rec["ok"])

                rc, exp = run_cli(["privacy-receipt", "--export", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(Path(exp["exported_path"]).is_file())

                rc, prev = run_cli(["import-old-os", str(old), "--categories", "Documents", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(prev["total_files"], 1)

                rc, app = run_cli(["import-old-os", str(old), "--categories", "Documents", "--apply", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(app["copied_count"], 1)

                rc, und = run_cli(["import-old-os", "--undo", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(und["removed_count"], 1)
            finally:
                if old_sios is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_sios
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print(f'{(time.perf_counter()-t0)*1000:.2f}')",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ms = float(proc.stdout.strip().splitlines()[-1])
        self.assertLessEqual(ms, 80.0, f"CLI import took {ms:.2f} ms (> 80 ms)")

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for phrase in ("show my privacy receipt", "prove my privacy", "what data leaves my pc"):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "privacy_receipt")
                self.assertEqual(r.suggested_tab, "privacy")
                self.assertIn("privacy_receipt", r.data)
                self.assertEqual(r.data["privacy_receipt"]["telemetry_bytes_sent"], 0)

            r_imp = route_chat_message("import files from my old os", base_dir=base)
            self.assertTrue(r_imp.handled)
            self.assertEqual(r_imp.intent, "old_os_import_status")
            self.assertTrue(r_imp.data["read_only"])

    def test_headless_chrome_lazy_card_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            old = root / "old_os" / "Users" / "Alex"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (old / "Documents").mkdir(parents=True)
            # Filename containing XSS payload to verify textContent-only DOM rendering
            (old / "Documents" / "note.txt").write_text("hi", encoding="utf-8")
            # State file with XSS-like name inside base_dir to verify privacy receipt DOM safety
            xss_state = base / '<img src=x onerror="window.__xss35=1">.json'
            xss_state.write_text('{"ok": true}\n', encoding="utf-8")
            os.chmod(xss_state, 0o644)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged & 0 eager fetches of /api/privacy/receipt
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [u for u in init["fetches"] if "/api/privacy/receipt" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Privacy & Kernel tab -> lazy load Privacy Proof Receipt card
                cdp.eval_js('window.__siosControlCenter.openTab("privacy")')
                loaded = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-pr-checks-list").textContent.includes("SHA-256 Fingerprint")',
                        'document.getElementById("cc-pr-checks-list").textContent',
                    )
                )
                self.assertIn("SHA-256 Fingerprint", loaded)
                self.assertIn("<img src=x", loaded)
                self.assertIsNone(cdp.eval_js("window.__xss35 || null"))

                # Preview Old-OS Import via card UI
                cdp.eval_js(
                    f'(() => {{ document.getElementById("cc-oldos-source-input").value = {json.dumps(str(old))}; document.getElementById("cc-oldos-preview-btn").click(); }})()'
                )
                prev_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-oldos-preview-box").textContent.includes("nothing has been copied yet")',
                        'document.getElementById("cc-oldos-preview-box").textContent',
                    )
                )
                self.assertIn("Found 1 file", prev_txt)
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()

    def test_ast_py310_function_length_no_sudo_and_manifest_integrity(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        files = [
            repo / "src/sios/core/privacy_receipt.py",
            repo / "src/sios/core/old_os_import.py",
            repo / "src/sios/ui/privacy_import_api.py",
        ]
        for path in files:
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("sudo ", src)
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    length = int(end) - int(node.lineno) + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        health = verify_protected_core(root=repo)
        self.assertTrue(health.get("healthy"), health)
        self.assertEqual(health.get("mismatches", []), [])


if __name__ == "__main__":
    unittest.main()
