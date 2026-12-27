"""Comprehensive tests for Upgrade 33 (ADR 0107): Smart Folder Organizer & Ready-to-Run Check."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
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

from sios.cli import build_parser
from sios.core.chat_router import route_chat_message
from sios.core.folder_organizer import (
    apply_organization,
    get_organize_history,
    plan_organization,
    undo_organization,
)
from sios.core.ready_launcher import check_ready
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer
from tests.helpers import fetch_session_token


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    with_token: bool = True,
) -> tuple[int, dict[str, Any]]:
    url = f"http://{host}:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {"Origin": f"http://{host}:{port}"}
    if with_token:
        headers["X-SiOS-Token"] = fetch_session_token(host, port)
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _wait_js(cond: str, ret: str, timeout_ms: int = 4000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({cond}) return resolve({ret});
        }} catch (_e) {{}}
        if (Date.now() - start > {timeout_ms}) return reject(new Error("timeout waiting for: " + {json.dumps(cond)}));
        setTimeout(tick, 40);
      }};
      tick();
    }})"""


class TestSmartFolderOrganizer(unittest.TestCase):
    def test_preview_apply_collision_safe_and_full_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)

            # Loose files across categories
            (dl / "report.pdf").write_bytes(b"%PDF-1.4 report")
            (dl / "budget.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            (dl / "photo.png").write_bytes(b"PNGDATA")
            (dl / "clip.mp4").write_bytes(b"MP4DATA")
            (dl / "song.mp3").write_bytes(b"MP3DATA")
            (dl / "backup.zip").write_bytes(b"PK\x03\x04")
            (dl / "setup.AppImage").write_bytes(b"ELF")
            (dl / "mystery.xyz").write_text("other", encoding="utf-8")

            # Existing subfolder with a file colliding in name -> must NOT overwrite!
            existing_docs = dl / "Documents"
            existing_docs.mkdir()
            (existing_docs / "report.pdf").write_bytes(b"ORIGINAL_EXISTING_PDF")
            (existing_docs / "already_inside.txt").write_text("untouched", encoding="utf-8")

            # Hidden file and symlink -> must be skipped safely
            (dl / ".hidden_note").write_text("secret", encoding="utf-8")
            outside = root / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            (dl / "link.txt").symlink_to(outside)

            preview = plan_organization("Downloads", base_dir=base, home_dir=home)
            self.assertTrue(preview["ok"], preview)
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["file_count"], 8)
            self.assertEqual(preview["folder_count"], 8)
            self.assertEqual(preview["skipped_hidden"], 1)
            self.assertEqual(preview["skipped_symlinks"], 1)
            self.assertTrue(preview["confirm_token"])
            self.assertIn("Ready to tidy 8 files into 8 folders in Downloads", preview["summary"])

            # Dry-run must NOT have moved anything
            self.assertTrue((dl / "report.pdf").is_file())
            self.assertFalse((dl / "Images").exists())

            # Invalid token refused
            bad = apply_organization("not-a-valid-token", base_dir=base, home_dir=home)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "invalid_or_expired_token")

            # Valid single-use token applies cleanly
            token = preview["confirm_token"]
            applied = apply_organization(token, base_dir=base, home_dir=home)
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["moved_count"], 8)

            # Collision-safe: existing Documents/report.pdf intact, moved file became report (2).pdf
            self.assertEqual((existing_docs / "report.pdf").read_bytes(), b"ORIGINAL_EXISTING_PDF")
            self.assertEqual((existing_docs / "report (2).pdf").read_bytes(), b"%PDF-1.4 report")
            self.assertEqual((existing_docs / "already_inside.txt").read_text(encoding="utf-8"), "untouched")
            self.assertTrue((dl / "Images" / "photo.png").is_file())
            self.assertTrue((dl / "Spreadsheets" / "budget.csv").is_file())
            self.assertTrue((dl / "Videos" / "clip.mp4").is_file())
            self.assertTrue((dl / "Audio" / "song.mp3").is_file())
            self.assertTrue((dl / "Archives" / "backup.zip").is_file())
            self.assertTrue((dl / "Installers" / "setup.AppImage").is_file())
            self.assertTrue((dl / "Other" / "mystery.xyz").is_file())

            # Hidden file and symlink remained untouched at top level
            self.assertTrue((dl / ".hidden_note").is_file())
            self.assertTrue((dl / "link.txt").is_symlink())

            # History file has 0o600 permissions
            hist_path = base / "organize_history.json"
            self.assertTrue(hist_path.is_file())
            self.assertEqual(stat.S_IMODE(hist_path.stat().st_mode), 0o600)
            hist = get_organize_history(base_dir=base)
            self.assertTrue(hist["can_undo"])

            # Single-use token cannot be replayed
            replay = apply_organization(token, base_dir=base, home_dir=home)
            self.assertFalse(replay["ok"])
            self.assertEqual(replay["error"], "invalid_or_expired_token")

            # One-click Undo restores all 8 files and removes empty created subfolders (keeps pre-existing Documents/)
            undone = undo_organization(base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"], undone)
            self.assertEqual(undone["restored_count"], 8)
            self.assertEqual(undone["skipped_count"], 0)
            self.assertTrue((dl / "report.pdf").is_file())
            self.assertEqual((dl / "report.pdf").read_bytes(), b"%PDF-1.4 report")
            self.assertEqual((existing_docs / "report.pdf").read_bytes(), b"ORIGINAL_EXISTING_PDF")
            self.assertTrue(existing_docs.is_dir())
            self.assertFalse((dl / "Images").exists())
            self.assertFalse((dl / "Spreadsheets").exists())

            # Undo when nothing left returns clean error
            again = undo_organization(base_dir=base, home_dir=home)
            self.assertFalse(again["ok"])
            self.assertEqual(again["error"], "nothing_to_undo")

    def test_undo_does_not_overwrite_occupied_original_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "notes.txt").write_text("old_version", encoding="utf-8")

            preview = plan_organization("Downloads", base_dir=base, home_dir=home)
            applied = apply_organization(preview["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(applied["ok"])

            # User creates a new notes.txt at original path before clicking Undo
            (dl / "notes.txt").write_text("brand_new_version", encoding="utf-8")

            undone = undo_organization(base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["restored_count"], 0)
            self.assertEqual(undone["skipped_count"], 1)
            self.assertEqual((dl / "notes.txt").read_text(encoding="utf-8"), "brand_new_version")
            self.assertEqual((dl / "Documents" / "notes.txt").read_text(encoding="utf-8"), "old_version")

    def test_audit4_security_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            (home / "Downloads").mkdir(parents=True, exist_ok=True)
            (home / ".ssh").mkdir(parents=True, exist_ok=True)
            (home / "PrivateStuff").mkdir(parents=True, exist_ok=True)

            # Symlinked folder inside Downloads pointing outside
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            (home / "Downloads" / "escape_link").symlink_to(outside_dir)

            for bad_target in (
                "~/.ssh",
                str(home / ".ssh"),
                "/etc",
                "../",
                "Downloads/../../etc",
                "PrivateStuff",
                str(home / "Downloads" / "escape_link"),
                "Downloads; rm -rf /",
            ):
                res = plan_organization(bad_target, base_dir=base, home_dir=home)
                self.assertFalse(res["ok"], f"Should refuse {bad_target}: {res}")
                self.assertTrue(res.get("blocked"), f"Should mark blocked for {bad_target}: {res}")


class TestReadyLauncher(unittest.TestCase):
    def test_ready_binary_and_missing_app_and_installers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "home"
            home.mkdir(parents=True, exist_ok=True)

            # python3 is genuinely installed on this machine
            r_py = check_ready(
                "python3",
                base_dir=base,
                home_dir=home,
                disk_free_gb_override=25.0,
            )
            self.assertTrue(r_py["ok"], r_py)
            self.assertTrue(r_py["ready"], r_py)
            self.assertTrue(r_py["binary_found"])
            self.assertIn("Everything is ready — do you want to open python3 now?", r_py["prompt"])
            self.assertTrue(r_py["confirm_token"])
            self.assertIn(r_py["hardware_tier"], ("Weak", "Mid", "Strong"))
            self.assertIn(r_py["recommended_profile"], ("eco", "balanced", "full"))

            # Missing app must NOT claim ready
            r_missing = check_ready(
                "nonexistent_app_xyz_999",
                base_dir=base,
                home_dir=home,
                disk_free_gb_override=25.0,
            )
            self.assertTrue(r_missing["ok"])
            self.assertFalse(r_missing["ready"])
            self.assertIsNone(r_missing["confirm_token"])
            self.assertTrue(len(r_missing["next_steps"]) >= 1)

            # .exe without wine -> not ready + safe next step
            r_exe_no_wine = check_ready(
                "mygame.exe",
                base_dir=base,
                home_dir=home,
                runtimes_override={"wine": False},
                disk_free_gb_override=30.0,
            )
            self.assertTrue(r_exe_no_wine["ok"])
            self.assertFalse(r_exe_no_wine["ready"])
            self.assertIn("wine", r_exe_no_wine["missing_runtimes"])
            self.assertIsNone(r_exe_no_wine["confirm_token"])

            # .exe with wine + plenty of disk -> ready
            r_exe_wine = check_ready(
                "mygame.exe",
                base_dir=base,
                home_dir=home,
                runtimes_override={"wine": True},
                disk_free_gb_override=30.0,
            )
            self.assertTrue(r_exe_wine["ok"])
            self.assertTrue(r_exe_wine["ready"])
            self.assertIn("Everything is ready — do you want to open mygame.exe now?", r_exe_wine["prompt"])

            # .dmg on Linux -> never natively ready
            r_dmg = check_ready(
                "installer.dmg",
                base_dir=base,
                home_dir=home,
                disk_free_gb_override=30.0,
            )
            self.assertTrue(r_dmg["ok"])
            self.assertFalse(r_dmg["ready"])
            self.assertIn(".dmg", r_dmg["prompt"])

            # Low disk space triggers not-ready + Storage Cleaner advice
            r_low_disk = check_ready(
                "python3",
                base_dir=base,
                home_dir=home,
                disk_free_gb_override=0.2,
            )
            self.assertTrue(r_low_disk["ok"])
            self.assertFalse(r_low_disk["ready"])
            self.assertFalse(r_low_disk["disk_ok"])
            self.assertTrue(any("Storage Cleaner" in s for s in r_low_disk["next_steps"]))

            # Shell injection blocked
            r_inj = check_ready("firefox; rm -rf /", base_dir=base, home_dir=home)
            self.assertFalse(r_inj["ok"])
            self.assertTrue(r_inj["blocked"])
            self.assertIsNone(r_inj["confirm_token"])


class TestOrganizeReadyIntegration(unittest.TestCase):
    def test_http_auth_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "slides.pdf").write_bytes(b"%PDF-1.4")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Auth required
                code, _ = _http_json(host, port, "POST", "/api/files/organize/preview", {"folder": "Downloads"}, with_token=False)
                self.assertEqual(code, 403)
                code, _ = _http_json(host, port, "POST", "/api/ready/check", {"target": "python3"}, with_token=False)
                self.assertEqual(code, 403)

                # Blocked path returns 403
                code, body = _http_json(host, port, "POST", "/api/files/organize/preview", {"folder": "~/.ssh"})
                self.assertEqual(code, 403)
                self.assertTrue(body.get("blocked"))

                # Preview -> Apply -> Undo
                code, prev = _http_json(host, port, "POST", "/api/files/organize/preview", {"folder": "Downloads"})
                self.assertEqual(code, 200)
                self.assertEqual(prev["file_count"], 1)
                tok = prev["confirm_token"]

                code, app = _http_json(host, port, "POST", "/api/files/organize/apply", {"confirm_token": tok})
                self.assertEqual(code, 200)
                self.assertEqual(app["moved_count"], 1)
                self.assertTrue((dl / "Documents" / "slides.pdf").is_file())

                code, und = _http_json(host, port, "POST", "/api/files/organize/undo", {})
                self.assertEqual(code, 200)
                self.assertEqual(und["restored_count"], 1)
                self.assertTrue((dl / "slides.pdf").is_file())

                # Ready check endpoint
                code, rdy = _http_json(host, port, "POST", "/api/ready/check", {"target": "python3"})
                self.assertEqual(code, 200)
                self.assertTrue(rdy["ok"])
                self.assertTrue(rdy["ready"])
            finally:
                srv.stop()

    def test_cli_organize_ready_and_import_speed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            sios_dir = root / "sios_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "photo.jpg").write_bytes(b"JPG")

            old_home = os.environ.get("HOME")
            old_sios = os.environ.get("SIOS_HOME")
            os.environ["HOME"] = str(home)
            os.environ["SIOS_HOME"] = str(sios_dir)
            try:
                parser = build_parser()

                # Dry-run preview
                buf = io.StringIO()
                with redirect_stdout(buf):
                    args = parser.parse_args(["organize", "Downloads", "--json"])
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                prev = json.loads(buf.getvalue())
                self.assertTrue(prev["dry_run"])
                self.assertEqual(prev["file_count"], 1)

                # Apply
                buf = io.StringIO()
                with redirect_stdout(buf):
                    args = parser.parse_args(["organize", "Downloads", "--apply", "--json"])
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                app = json.loads(buf.getvalue())
                self.assertEqual(app["moved_count"], 1)
                self.assertTrue((dl / "Images" / "photo.jpg").is_file())

                # Undo
                buf = io.StringIO()
                with redirect_stdout(buf):
                    args = parser.parse_args(["organize", "--undo", "--json"])
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                und = json.loads(buf.getvalue())
                self.assertEqual(und["restored_count"], 1)
                self.assertTrue((dl / "photo.jpg").is_file())

                # Ready CLI
                buf = io.StringIO()
                with redirect_stdout(buf):
                    args = parser.parse_args(["ready", "python3", "--json"])
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                rdy = json.loads(buf.getvalue())
                self.assertTrue(rdy["ready"])
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_sios is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_sios

        # CLI import time <= 80 ms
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
            r1 = route_chat_message("organize my downloads", base_dir=base)
            self.assertEqual(r1.intent, "folder_organize_preview")
            self.assertTrue(r1.data["read_only"])

            r2 = route_chat_message("tidy up my desktop", base_dir=base)
            self.assertEqual(r2.intent, "folder_organize_preview")

            r3 = route_chat_message("undo folder organize", base_dir=base)
            self.assertEqual(r3.intent, "folder_organize_undo")

            r4 = route_chat_message("is blender ready to run", base_dir=base)
            self.assertEqual(r4.intent, "ready_check")

            r5 = route_chat_message("am I ready to run mygame.exe", base_dir=base)
            self.assertEqual(r5.intent, "ready_check")

    def test_headless_chrome_lazy_card_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "project_plan.pdf").write_bytes(b"%PDF-1.4 hi")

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

                # Verify 12 tabs and 0 eager fetches on initial page load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [u for u in init["fetches"] if "/api/files/organize" in u or "/api/ready/check" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Rewind & Focus tab
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                time.sleep(0.25)

                # Preview -> Confirm & Tidy -> Undo
                cdp.eval_js('document.getElementById("cc-org-preview-btn").click()')
                prev_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-org-results").textContent.includes("project_plan.pdf")',
                        'document.getElementById("cc-org-results").textContent',
                    )
                )
                self.assertIn("project_plan.pdf", prev_txt)

                cdp.eval_js('document.getElementById("cc-org-apply-btn").click()')
                app_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-org-status").textContent.includes("Tidied 1 file")',
                        'document.getElementById("cc-org-status").textContent',
                    )
                )
                self.assertIn("Tidied 1 file", app_txt)
                self.assertTrue((dl / "Documents" / "project_plan.pdf").is_file())

                cdp.eval_js('document.getElementById("cc-org-undo-btn").click()')
                undo_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-org-status").textContent.includes("Undid folder tidy")',
                        'document.getElementById("cc-org-status").textContent',
                    )
                )
                self.assertIn("Undid folder tidy", undo_txt)
                self.assertTrue((dl / "project_plan.pdf").is_file())

                # Ready-to-run check with XSS payload -> verify DOM safety
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-ready-input").value = '<img src=x onerror="window.__xss33=1">';
                      document.getElementById("cc-ready-btn").click();
                    })()"""
                )
                rdy_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-ready-result").textContent.includes("<img src=x")',
                        'document.getElementById("cc-ready-result").textContent',
                    )
                )
                self.assertIn("<img src=x", rdy_txt)
                self.assertIsNone(cdp.eval_js("window.__xss33 || null"))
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
            repo / "src/sios/core/folder_organizer.py",
            repo / "src/sios/core/ready_launcher.py",
            repo / "src/sios/ui/organize_ready_api.py",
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
        self.assertEqual(health.get("manifest_mismatches", []), [])
