"""Tests for Safe Storage Cleanup Assistant & 'Drop Anything' Smart File Action Advisor (ADR 0103)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.drop_advisor import suggest_file_actions
from sios.core.storage_cleaner import clean_items, list_trash_batches, scan_storage, undo_cleanup
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer


def _api_request(
    host: str,
    port: int,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    url = f"http://{host}:{port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Origin": f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-SiOS-Token"] = token
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


def _make_fake_home(root: Path) -> tuple[Path, Path]:
    home = root / "home"
    base = root / "sios_home"
    for folder in ("Documents", "Downloads", "Pictures", "Music", "Videos", "Desktop"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    (base / "cache").mkdir(parents=True, exist_ok=True)
    (base / "security").mkdir(parents=True, exist_ok=True)
    (home / ".cache" / "thumbnails").mkdir(parents=True, exist_ok=True)
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "gh").mkdir(parents=True, exist_ok=True)

    # Secrets that must NEVER be scanned or touched
    (home / ".ssh" / "id_rsa").write_text("PRIVATE-KEY-PLACEHOLDER", encoding="utf-8")
    (home / ".config" / "gh" / "hosts.yml").write_text("token: placeholder", encoding="utf-8")
    (home / "Documents" / ".env").write_text("SECRET=placeholder", encoding="utf-8")
    (base / "security" / "vault.key").write_text("SIOS-KEY-PLACEHOLDER", encoding="utf-8")
    return home, base


class TestStorageCleanupAndDrop(unittest.TestCase):
    def test_01_scan_identifies_large_duplicates_and_temp_while_skipping_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            big = home / "Downloads" / "big_video.bin"
            big.write_bytes(b"X" * 4096)

            orig = home / "Documents" / "report.pdf"
            dup = home / "Downloads" / "report_copy.pdf"
            orig.write_bytes(b"%PDF-1.4 identical-content-12345")
            dup.write_bytes(b"%PDF-1.4 identical-content-12345")

            tmp_dl = home / "Downloads" / "partial.crdownload"
            tmp_dl.write_bytes(b"partial")
            cache_f = base / "cache" / "old_preview.cache"
            cache_f.write_bytes(b"cached-bytes")
            thumb_f = home / ".cache" / "thumbnails" / "thumb1.png"
            thumb_f.write_bytes(b"thumb")

            # Symlink to secret inside Downloads must be ignored
            sym = home / "Downloads" / "harmless_link.txt"
            sym.symlink_to(home / ".ssh" / "id_rsa")

            res = scan_storage(base_dir=base, home_dir=home, large_threshold_bytes=2048)
            self.assertTrue(res["ok"])
            self.assertIn("used_percent", res["disk"])
            self.assertIn("free", res["disk"]["summary"].lower())

            paths = {c["path"] for c in res["candidates"]}
            cats = {c["path"]: c["category"] for c in res["candidates"]}
            self.assertIn(str(big.resolve()), paths)
            self.assertEqual(cats[str(big.resolve())], "large_file")
            self.assertIn(str(tmp_dl.resolve()), paths)
            self.assertEqual(cats[str(tmp_dl.resolve())], "temp_cache")
            self.assertIn(str(cache_f.resolve()), paths)
            self.assertIn(str(thumb_f.resolve()), paths)

            # Exactly one of orig/dup flagged as duplicate
            dup_matches = [c for c in res["candidates"] if c["category"] == "duplicate"]
            self.assertEqual(len(dup_matches), 1)

            # Zero secret/hidden/symlink paths ever appear
            for p in paths:
                self.assertNotIn(".ssh", p)
                self.assertNotIn(".config", p)
                self.assertNotIn(".env", p)
                self.assertNotIn("security", p)
                self.assertNotIn("harmless_link", p)

    def test_02_clean_stages_to_trash_and_undo_restores_without_overwriting_newer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            f1 = home / "Downloads" / "installer.tmp"
            f2 = home / "Downloads" / "huge.bin"
            f1.write_bytes(b"temp-data-123")
            f2.write_bytes(b"B" * 3000)

            scan = scan_storage(base_dir=base, home_dir=home, large_threshold_bytes=2048)
            ids = [c["id"] for c in scan["candidates"]]
            self.assertEqual(len(ids), 2)

            cleaned = clean_items(ids, base_dir=base, home_dir=home)
            self.assertTrue(cleaned["ok"])
            self.assertEqual(cleaned["moved_count"], 2)
            self.assertFalse(f1.exists())
            self.assertFalse(f2.exists())

            batch_id = cleaned["batch_id"]
            manifest = base / "trash" / batch_id / "manifest.json"
            self.assertTrue(manifest.is_file())
            batches = list_trash_batches(base)
            self.assertEqual(len(batches), 1)
            self.assertTrue(batches[0]["restorable"])

            # Create a newer file at f1's path to verify undo refuses to overwrite it
            f1.write_bytes(b"brand-new-user-file")

            undone = undo_cleanup(batch_id, base_dir=base, home_dir=home)
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["restored_count"], 1)
            self.assertEqual(len(undone["conflicts"]), 1)
            self.assertEqual(f1.read_bytes(), b"brand-new-user-file")
            self.assertTrue(f2.is_file())
            self.assertEqual(f2.read_bytes(), b"B" * 3000)

            # Removing the conflicting file allows restoring the remaining item cleanly
            f1.unlink()
            undone2 = undo_cleanup(batch_id, base_dir=base, home_dir=home)
            self.assertTrue(undone2["ok"])
            self.assertEqual(undone2["restored_count"], 1)
            self.assertEqual(f1.read_bytes(), b"temp-data-123")

    def test_03_clean_items_refuses_secret_hidden_and_symlink_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            sym = home / "Downloads" / "key_link.txt"
            sym.symlink_to(home / ".ssh" / "id_rsa")

            for bad in (
                str(home / ".ssh" / "id_rsa"),
                str(home / ".config" / "gh" / "hosts.yml"),
                str(home / "Documents" / ".env"),
                str(base / "security" / "vault.key"),
                str(sym),
            ):
                res = clean_items([bad], base_dir=base, home_dir=home)
                self.assertFalse(res["ok"], f"should refuse {bad}")
                self.assertTrue(res["blocked"], f"should mark blocked for {bad}")
            self.assertTrue((home / ".ssh" / "id_rsa").exists())

    def test_04_drop_advisor_suggests_actions_and_blocks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            samples = [
                ("Downloads/report.pdf", "document"),
                ("Downloads/archive.zip", "archive"),
                ("Downloads/setup.exe", "installer"),
                ("Downloads/photo.png", "image"),
                ("Downloads/song.mp3", "audio"),
                ("Downloads/clip.mp4", "video"),
                ("Downloads/notes.csv", "spreadsheet_data"),
                ("Downloads/tool.AppImage", "installer"),
            ]
            for rel, expected_kind in samples:
                fp = home / rel
                fp.write_bytes(b"sample-bytes")
                res = suggest_file_actions(fp, base_dir=base, home_dir=home)
                self.assertTrue(res["ok"], f"failed for {rel}: {res}")
                self.assertTrue(res["dry_run"])
                self.assertEqual(res["file_kind"], expected_kind)
                self.assertGreaterEqual(len(res["actions"]), 2)
                self.assertLessEqual(len(res["actions"]), 4)
                self.assertTrue(fp.exists())

            # Secret, hidden, and symlink paths are hard-blocked
            sym = home / "Downloads" / "link_to_secret.pdf"
            sym.symlink_to(home / ".ssh" / "id_rsa")
            for bad in (
                home / ".ssh" / "id_rsa",
                home / ".config" / "gh" / "hosts.yml",
                home / "Documents" / ".env",
                sym,
            ):
                res = suggest_file_actions(bad, base_dir=base, home_dir=home)
                self.assertFalse(res["ok"])
                self.assertTrue(res["blocked"])

    def test_05_http_api_auth_confirmation_and_403_on_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                tmp_file = home / "Downloads" / "old_download.tmp"
                tmp_file.write_bytes(b"junk-bytes")
                pdf_file = home / "Downloads" / "guide.pdf"
                pdf_file.write_bytes(b"%PDF-1.4")

                srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
                host, port = srv.start()
                token = srv.session_token
                try:
                    # Missing session token -> 403
                    code_unauth, _ = _api_request(host, port, "/api/storage/scan")
                    self.assertEqual(code_unauth, 403)

                    # Authorized scan -> 200
                    code_scan, scan_data = _api_request(host, port, "/api/storage/scan", token=token)
                    self.assertEqual(code_scan, 200)
                    self.assertTrue(scan_data["ok"])
                    cand_ids = [c["id"] for c in scan_data["candidates"] if c["name"] == "old_download.tmp"]
                    self.assertEqual(len(cand_ids), 1)

                    # Clean without confirmation -> 403 requires_confirmation
                    code_no_conf, body_no_conf = _api_request(
                        host,
                        port,
                        "/api/storage/clean",
                        method="POST",
                        token=token,
                        payload={"item_ids": cand_ids},
                    )
                    self.assertEqual(code_no_conf, 403)
                    self.assertTrue(body_no_conf.get("requires_confirmation"))

                    # Request two-step confirmation token and approve
                    target = ",".join(sorted(cand_ids))
                    c_code, c_req = _api_request(
                        host,
                        port,
                        "/api/confirm/challenge",
                        method="POST",
                        token=token,
                        payload={"action": "storage_clean", "target": target, "summary": "Clean temp file"},
                    )
                    self.assertEqual(c_code, 200)
                    cid = c_req["challenge_id"]
                    a_code, a_res = _api_request(
                        host,
                        port,
                        "/api/confirm/approve",
                        method="POST",
                        token=token,
                        extra_headers={"X-SiOS-Confirm": "1"},
                        payload={"challenge_id": cid},
                    )
                    self.assertEqual(a_code, 200)
                    approval_tok = a_res["approval_token"]

                    # Clean with valid token -> 200
                    code_clean, clean_res = _api_request(
                        host,
                        port,
                        "/api/storage/clean",
                        method="POST",
                        token=token,
                        payload={"item_ids": cand_ids, "confirm_token": approval_tok},
                    )
                    self.assertEqual(code_clean, 200)
                    self.assertTrue(clean_res["ok"])
                    self.assertFalse(tmp_file.exists())
                    batch_id = clean_res["batch_id"]

                    # Undo without confirmation -> 403
                    code_u_no, body_u_no = _api_request(
                        host,
                        port,
                        "/api/storage/undo",
                        method="POST",
                        token=token,
                        payload={"batch_id": batch_id},
                    )
                    self.assertEqual(code_u_no, 403)
                    self.assertTrue(body_u_no.get("requires_confirmation"))

                    # Undo with valid confirmation -> 200 and restored
                    _, u_req = _api_request(
                        host,
                        port,
                        "/api/confirm/challenge",
                        method="POST",
                        token=token,
                        payload={"action": "storage_undo", "target": batch_id, "summary": "Restore batch"},
                    )
                    _, u_app = _api_request(
                        host,
                        port,
                        "/api/confirm/approve",
                        method="POST",
                        token=token,
                        extra_headers={"X-SiOS-Confirm": "1"},
                        payload={"challenge_id": u_req["challenge_id"]},
                    )
                    code_undo, undo_res = _api_request(
                        host,
                        port,
                        "/api/storage/undo",
                        method="POST",
                        token=token,
                        payload={"batch_id": batch_id, "confirm_token": u_app["approval_token"]},
                    )
                    self.assertEqual(code_undo, 200)
                    self.assertEqual(undo_res["restored_count"], 1)
                    self.assertTrue(tmp_file.exists())

                    # Drop advisor: allowed file -> 200, secret file -> 403
                    code_ok, sug_ok = _api_request(
                        host,
                        port,
                        "/api/files/suggest-actions",
                        method="POST",
                        token=token,
                        payload={"path": str(pdf_file)},
                    )
                    self.assertEqual(code_ok, 200)
                    self.assertTrue(sug_ok["ok"])
                    self.assertGreaterEqual(len(sug_ok["actions"]), 2)

                    code_sec, sug_sec = _api_request(
                        host,
                        port,
                        "/api/files/suggest-actions",
                        method="POST",
                        token=token,
                        payload={"path": str(home / ".ssh" / "id_rsa")},
                    )
                    self.assertEqual(code_sec, 403)
                    self.assertTrue(sug_sec.get("blocked"))
                finally:
                    srv.stop()
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home

    def test_06_cli_and_offline_chat_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            temp_f = home / "Downloads" / "stale.tmp"
            temp_f.write_bytes(b"stale-data")

            env = dict(os.environ)
            env["HOME"] = str(home)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            # CLI scan
            p_scan = subprocess.run(
                [sys.executable, "-m", "sios.cli", "cleanup", "scan", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_scan.returncode, 0, p_scan.stderr)
            scan_out = json.loads(p_scan.stdout)
            item_id = scan_out["candidates"][0]["id"]

            # CLI clean without --yes refused
            p_no = subprocess.run(
                [sys.executable, "-m", "sios.cli", "cleanup", "clean", item_id, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(p_no.returncode, 0)

            # CLI clean --yes + undo --yes
            p_clean = subprocess.run(
                [sys.executable, "-m", "sios.cli", "cleanup", "clean", item_id, "--yes", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_clean.returncode, 0, p_clean.stderr)
            batch_id = json.loads(p_clean.stdout)["batch_id"]
            self.assertFalse(temp_f.exists())

            p_undo = subprocess.run(
                [sys.executable, "-m", "sios.cli", "cleanup", "undo", batch_id, "--yes", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_undo.returncode, 0, p_undo.stderr)
            self.assertTrue(temp_f.exists())

            # Chat router intents (and existing downloads cleanup still works)
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                for phrase in ("why is my disk full", "free up space", "check disk space"):
                    r = route_chat_message(phrase, base_dir=base)
                    self.assertIsNotNone(r, phrase)
                    self.assertEqual(r.intent, "storage_cleanup_scan")
                    self.assertFalse(r.data.get("mutated"))

                r_undo = route_chat_message("undo cleanup", base_dir=base)
                self.assertIsNotNone(r_undo)
                self.assertEqual(r_undo.intent, "storage_cleanup_undo_preview")

                r_existing = route_chat_message("clean up my downloads", base_dir=base)
                self.assertIsNotNone(r_existing)
                self.assertEqual(r_existing.intent, "files_cleanup_preview")
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home

    def test_07_headless_chrome_lazy_card_and_drop_advisor(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _OVERFLOW, _find_chrome, _open_cdp_session, _wait_js

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Chrome/Chromium binary not available")

        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            sample_pdf = home / "Downloads" / "welcome_guide.pdf"
            sample_pdf.write_bytes(b"%PDF-1.4 welcome")
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
                host, port = srv.start()
                proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
                try:
                    cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(
                        _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                    )
                    self.assertTrue(ready)
                    time.sleep(0.35)

                    # 0 eager /api/storage/ fetches on load; 12 tabs unchanged
                    init = cdp.eval_js(
                        '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                        'tabs: document.querySelectorAll(".cc-tab").length, ' + _OVERFLOW + "}))()"
                    )
                    eager = [u for u in init["fetches"] if "/api/storage/" in u]
                    self.assertEqual(eager, [], f"eager storage fetches: {eager}")
                    self.assertEqual(init["tabs"], 12)

                    # Open Files tab -> lazy loads /api/storage/scan
                    cdp.eval_js('window.__siosControlCenter.openTab("files")')
                    summary_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-storage-summary") && '
                            'document.getElementById("cc-storage-summary").textContent.includes("Your disk is")',
                            'document.getElementById("cc-storage-summary").textContent',
                        )
                    )
                    self.assertIn("Your disk is", summary_txt)

                    # Submit file path to Drop Anything form
                    path_js = json.dumps(str(sample_pdf))
                    cdp.eval_js(
                        f'(() => {{ const inp = document.getElementById("cc-drop-path-input"); '
                        f'inp.value = {path_js}; '
                        f'document.getElementById("cc-drop-advisor-form").requestSubmit(); }})()'
                    )
                    drop_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-drop-result") && '
                            'document.getElementById("cc-drop-result").textContent.includes("welcome_guide.pdf")',
                            'document.getElementById("cc-drop-result").textContent',
                        )
                    )
                    self.assertIn("welcome_guide.pdf", drop_txt)
                    self.assertIn("Open with best app", drop_txt)
                    self.assertEqual(cdp.console_errors, [])
                    self.assertEqual(cdp.page_errors, [])
                finally:
                    cdp.close()
                    proc.terminate()
                    proc.wait(timeout=5)
                    srv.stop()
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home


if __name__ == "__main__":
    unittest.main()
