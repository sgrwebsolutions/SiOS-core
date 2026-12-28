"""Tests for Automatic Pre-Change File Safety Net & One-Click Undo Last Change (ADR 0136)."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.core.batch_renamer import execute_batch_rename, preview_batch_rename
from sios.core.command_palette import search_palette
from sios.core.duplicate_finder import execute_trash_duplicates, preview_trash_duplicates
from sios.core.file_recovery import list_file_snapshots, snapshot_before_change
from sios.core.folder_organizer import apply_organization, plan_organization
from sios.core.human_settings import apply_human_setting
from sios.core.rewind_hub import apply_undo_last, preview_undo_last
from sios.core.smart_home_hub import build_today_hub
from sios.files.organizer import apply_folder_cleanup
from sios.ui.perf_recovery_api import verify_protected_core
from sios.tools import tool_write_file
from sios.ui.web_shell import BreathShellServer


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return int(exc.code), payload


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({expr}) return resolve(true);
        }} catch (e) {{}}
        if (Date.now() - start > {timeout_ms}) return reject(new Error("timeout waiting for condition"));
        setTimeout(tick, 40);
      }};
      tick();
    }})"""


class TestAutoSnapshotAndOneClickUndo(unittest.TestCase):
    def test_auto_snapshot_on_overwrite_move_rename_delete_and_secret_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            downloads = home / "Downloads"
            base.mkdir()
            docs.mkdir(parents=True)
            downloads.mkdir(parents=True)

            # 1. Secret file MUST NEVER be snapshotted
            secret_file = docs / "passwords.txt"
            secret_file.write_text("bank=super-secret-123\n", encoding="utf-8")
            sec_res = snapshot_before_change(
                secret_file, reason="test_secret", home_dir=home, base_dir=base
            )
            self.assertFalse(sec_res["ok"])
            self.assertEqual(sec_res.get("error"), "secret_path_blocked")
            snaps_after_secret = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertEqual(snaps_after_secret["count"], 0)

            # 2. Automatic snapshot on tool_write_file overwrite
            old_sios_home = os.environ.get("SIOS_HOME")
            old_home = os.environ.get("HOME")
            try:
                os.environ["SIOS_HOME"] = str(base)
                os.environ["HOME"] = str(home)
                essay = docs / "project_alpha_notes.txt"
                essay.write_text("Original essay draft v1", encoding="utf-8")
                out = tool_write_file({"path": str(essay), "content": "Accidental overwrite v2"})
                self.assertIn("Wrote", out)
                self.assertEqual(essay.read_text(encoding="utf-8"), "Accidental overwrite v2")
            finally:
                if old_sios_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_sios_home
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

            snaps = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertGreaterEqual(snaps["count"], 1)
            self.assertEqual(snaps["snapshots"][0]["filename"], "project_alpha_notes.txt")
            self.assertEqual(snaps["snapshots"][0]["reason"], "write_overwrite")

            # 3. Automatic snapshot on folder_organizer move
            dl_pdf = downloads / "report_q1.pdf"
            dl_pdf.write_bytes(b"%PDF-1.4 sample content")
            plan = plan_organization(str(downloads), base_dir=base, home_dir=home)
            self.assertTrue(plan["ok"], plan)
            applied_org = apply_organization(plan["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(applied_org["ok"], applied_org)
            snaps_org = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertIn("report_q1.pdf", [s["filename"] for s in snaps_org["snapshots"]])

            # 4. Automatic snapshot on batch_renamer rename
            rn_dir = docs / "rename_test"
            rn_dir.mkdir()
            rn_file = rn_dir / "My   Draft  File.txt"
            rn_file.write_text("draft body", encoding="utf-8")
            rn_prev = preview_batch_rename(
                str(rn_dir), rule="clean_names", sios_home=base, home_dir=home
            )
            self.assertTrue(rn_prev["ok"], rn_prev)
            rn_exec = execute_batch_rename(
                rn_prev["confirm_token"], sios_home=base, home_dir=home
            )
            self.assertTrue(rn_exec["ok"], rn_exec)
            snaps_rn = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertIn("My   Draft  File.txt", [s["filename"] for s in snaps_rn["snapshots"]])

            # 5. Automatic snapshot on duplicate_finder trash
            dup_dir = docs / "dupes_test"
            dup_dir.mkdir()
            (dup_dir / "a_keep.txt").write_text("identical bytes 999", encoding="utf-8")
            dup_b = dup_dir / "b_copy.txt"
            dup_b.write_text("identical bytes 999", encoding="utf-8")
            dup_prev = preview_trash_duplicates(
                [str(dup_b)], sios_home=base, home_dir=home
            )
            self.assertTrue(dup_prev["ok"], dup_prev)
            dup_exec = execute_trash_duplicates(
                dup_prev["confirm_token"], sios_home=base, home_dir=home
            )
            self.assertTrue(dup_exec["ok"], dup_exec)
            snaps_dup = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertIn("b_copy.txt", [s["filename"] for s in snaps_dup["snapshots"]])

            # 6. Automatic snapshot on files/organizer.py apply_folder_cleanup
            cl_dir = downloads / "cleanup_sub"
            cl_dir.mkdir()
            (cl_dir / "photo_tokyo.jpg").write_bytes(b"\xff\xd8\xff\xe0jpgdata")
            cl_res = apply_folder_cleanup(cl_dir, base_dir=base)
            self.assertTrue(cl_res["ok"])
            snaps_cl = list_file_snapshots(home_dir=home, base_dir=base)
            self.assertIn("photo_tokyo.jpg", [s["filename"] for s in snaps_cl["snapshots"]])

            # Verify passwords.txt STILL never appeared in snapshots
            all_names = [s["filename"] for s in snaps_cl["snapshots"]]
            self.assertNotIn("passwords.txt", all_names)

    def test_preview_and_apply_undo_last_for_file_and_os_setting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)

            # Initially nothing to undo
            empty = preview_undo_last(base_dir=base, home_dir=home)
            self.assertTrue(empty["ok"])
            self.assertFalse(empty["has_undo"])
            self.assertEqual(empty["confirm_token"], "")

            # 1. File change via auto-snapshot -> preview_undo_last -> apply_undo_last
            note = docs / "alex_letter.txt"
            note.write_text("Version 1 original", encoding="utf-8")
            snap = snapshot_before_change(note, reason="write_overwrite", home_dir=home, base_dir=base)
            self.assertTrue(snap["ok"])
            note.write_text("Version 2 broken", encoding="utf-8")

            prev_file = preview_undo_last(base_dir=base, home_dir=home)
            self.assertTrue(prev_file["ok"])
            self.assertTrue(prev_file["has_undo"])
            self.assertTrue(prev_file["confirm_token"].startswith("rwd_"))
            self.assertEqual(prev_file["entry"]["source"], "file_snapshots")
            self.assertIn("alex_letter.txt", prev_file["what_changed"])
            self.assertIn("--confirm", prev_file["confirm_command"])

            applied_file = apply_undo_last(prev_file["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(applied_file["ok"], applied_file)
            self.assertEqual(note.read_text(encoding="utf-8"), "Version 1 original")

            # Reusing single-use token MUST fail
            reused = apply_undo_last(prev_file["confirm_token"], base_dir=base, home_dir=home)
            self.assertFalse(reused["ok"])
            self.assertEqual(reused.get("error"), "invalid_or_expired_token")

            # 2. OS setting change -> preview_undo_last -> apply_undo_last
            set_res = apply_human_setting("text_size", "large", base_dir=base)
            self.assertTrue(set_res["ok"], set_res)
            prev_os = preview_undo_last(base_dir=base, home_dir=home)
            self.assertTrue(prev_os["ok"])
            self.assertTrue(prev_os["has_undo"])
            self.assertEqual(prev_os["entry"]["source"], "human_settings")

            applied_os = apply_undo_last(prev_os["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(applied_os["ok"], applied_os)

    def test_api_rewind_undo_last_auth_and_token_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)

            doc = docs / "budget.txt"
            doc.write_text("before", encoding="utf-8")
            snapshot_before_change(doc, reason="write_overwrite", home_dir=home, base_dir=base)
            doc.write_text("after", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Audit 5: unauthenticated GET / must not leak session token
                with urlopen(f"http://{host}:{port}/", timeout=10) as resp:
                    html = resp.read().decode("utf-8", errors="replace")
                    self.assertNotIn(srv.session_token, html)

                # Unauthenticated GET/POST /api/rewind/undo-last rejected with 401/403
                st_u_get, _ = _http_json(host, port, "GET", "/api/rewind/undo-last")
                self.assertIn(st_u_get, (401, 403))
                st_u_post, _ = _http_json(host, port, "POST", "/api/rewind/undo-last", body={})
                self.assertIn(st_u_post, (401, 403))

                # Authenticated POST without confirm_token rejected with 400
                st_no_tok, p_no_tok = _http_json(
                    host, port, "POST", "/api/rewind/undo-last", token=srv.session_token, body={}
                )
                self.assertEqual(st_no_tok, 400)
                self.assertFalse(p_no_tok["ok"])

                # Authenticated GET preview returns plain-English preview + token
                st_get, prev = _http_json(
                    host, port, "GET", "/api/rewind/undo-last", token=srv.session_token
                )
                self.assertEqual(st_get, 200)
                self.assertTrue(prev["ok"])
                self.assertTrue(prev["has_undo"])
                tok = prev["confirm_token"]
                self.assertTrue(tok)

                # Authenticated POST with valid token restores the file
                st_post, res = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/undo-last",
                    token=srv.session_token,
                    body={"confirm_token": tok},
                )
                self.assertEqual(st_post, 200, res)
                self.assertTrue(res["ok"])
                self.assertEqual(doc.read_text(encoding="utf-8"), "before")

                # Replaying the same token fails with 409
                st_replay, res_replay = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/undo-last",
                    token=srv.session_token,
                    body={"confirm_token": tok},
                )
                self.assertEqual(st_replay, 409)
                self.assertFalse(res_replay["ok"])
            finally:
                srv.stop()

    def test_cli_sios_undo_and_lazy_import_speed(self) -> None:
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)

            target = docs / "cli_demo.txt"
            target.write_text("cli original", encoding="utf-8")
            snapshot_before_change(target, reason="write_overwrite", home_dir=home, base_dir=base)
            target.write_text("cli modified", encoding="utf-8")

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)
            env["PYTHONPATH"] = repo_src

            # Preview via sios undo --json
            p_prev = subprocess.run(
                [sys.executable, "-m", "sios.cli", "undo", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_prev.returncode, 0, p_prev.stderr)
            prev_data = json.loads(p_prev.stdout)
            self.assertTrue(prev_data["ok"])
            self.assertTrue(prev_data["has_undo"])
            tok = prev_data["confirm_token"]
            self.assertTrue(tok)

            # Apply via sios undo --apply --confirm <token> --json
            p_apply = subprocess.run(
                [sys.executable, "-m", "sios.cli", "undo", "--apply", "--confirm", tok, "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_apply.returncode, 0, p_apply.stderr)
            apply_data = json.loads(p_apply.stdout)
            self.assertTrue(apply_data["ok"], apply_data)
            self.assertEqual(target.read_text(encoding="utf-8"), "cli original")

        # Verify lazy CLI import median <= 45 ms
        timings_ms: list[float] = []
        env_speed = dict(os.environ)
        env_speed["PYTHONPATH"] = repo_src
        for _ in range(5):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
                ],
                capture_output=True,
                text=True,
                env=env_speed,
                timeout=10,
                check=True,
            )
            timings_ms.append(float(proc.stdout.strip()))
        med = statistics.median(timings_ms)
        self.assertLessEqual(med, 45.0, f"import sios.cli median too slow: {med:.1f}ms ({timings_ms})")

    def test_command_palette_and_smart_home_starters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            pal = search_palette("undo", sios_home=base)
            self.assertTrue(pal["ok"])
            self.assertGreaterEqual(len(pal["items"]), 1)
            self.assertEqual(pal["items"][0]["id"], "quick:undo_last_change")
            self.assertEqual(pal["items"][0]["title"], "Undo last change")

            hub = build_today_hub(sios_home=base)
            self.assertTrue(hub["ok"])
            titles = [c["title"] for c in hub["cards"]]
            for expected in ("Undo or get a file back", "Why is my PC slow?", "Open an app or game"):
                self.assertIn(expected, titles, f"Missing starter '{expected}' in {titles}")

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_undo_last_button_lazy_and_working(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)

            sample = docs / "chrome_undo_test.txt"
            sample.write_text("original chrome text", encoding="utf-8")
            snapshot_before_change(sample, reason="write_overwrite", home_dir=home, base_dir=base)
            sample.write_text("edited chrome text", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("btn-undo-last"))'
                    )
                )

                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      btnText: (document.getElementById("btn-undo-last")?.textContent || "").trim(),
                      modalHidden: Boolean(document.getElementById("undo-last-modal")?.hidden),
                      eagerUndo: (window.__ccFetchLog || []).filter(u => u.includes("/api/rewind/undo-last")),
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["btnText"], "Undo last change")
                self.assertTrue(init_state["modalHidden"])
                self.assertEqual(init_state["eagerUndo"], [])
                self.assertEqual(init_state["errs"], [])

                # Click "Undo last change" -> loads preview cleanly
                cdp.eval_js('document.getElementById("btn-undo-last").click()')
                cdp.eval_js(
                    _wait_js(
                        '!document.getElementById("undo-last-confirm-btn").hidden && (document.getElementById("undo-last-summary")?.textContent || "").includes("chrome_undo_test.txt")'
                    )
                )

                # Click "Confirm Undo" -> restores the file
                cdp.eval_js('document.getElementById("undo-last-confirm-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("undo-last-source-badge")?.textContent || "") === "restored"'
                    )
                )
                self.assertEqual(sample.read_text(encoding="utf-8"), "original chrome text")
                errs_after = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs_after, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
