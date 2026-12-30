"""Comprehensive tests for Upgrade 32 (ADR 0106): Smart Workspaces & Everyday File Finder."""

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
from sios.core.hardware_tuner import get_tuning_profile, set_tuning_profile
from sios.core.human_finder import find_human_files, parse_file_query
from sios.core.human_settings import apply_human_setting, get_human_settings
from sios.core.smart_resume import (
    delete_workspace,
    list_workspaces,
    request_delete_workspace,
    resume_workspace,
    save_workspace,
    undo_workspace_switch,
)
from sios.core.workspace_mode import get_interface_mode, set_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.approval_dialog import StaticApprovalVerifier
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


class TestSmartResumeWorkspaces(unittest.TestCase):
    def test_save_list_resume_undo_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents" / "ProjectAlpha"
            docs.mkdir(parents=True, exist_ok=True)

            # Configure "Study" state
            set_interface_mode("hybrid", base_dir=base, source="test")
            set_tuning_profile("eco", base_dir=base, source="test")
            apply_human_setting(key="text_size", value="large", base_dir=base, source="test")
            apply_human_setting(key="warm_screen", value=True, base_dir=base, source="test")
            apply_human_setting(key="quiet_mode", value=True, base_dir=base, source="test")

            saved = save_workspace(
                "Study",
                note="Reading ProjectAlpha chapters",
                folder=docs,
                base_dir=base,
                home_dir=home,
            )
            self.assertTrue(saved["ok"], saved)
            self.assertEqual(saved["workspace"]["name"], "Study")
            self.assertEqual(saved["workspace"]["interface_mode"], "hybrid")
            self.assertEqual(saved["workspace"]["power_profile"], "eco")
            self.assertTrue(saved["workspace"]["human_settings"]["warm_screen"])
            self.assertEqual(saved["workspace"]["folder_label"], "Documents")

            # Verify 0o600 permissions
            ws_file = base / "workspaces.json"
            self.assertTrue(ws_file.is_file())
            self.assertEqual(stat.S_IMODE(ws_file.stat().st_mode), 0o600)

            # Switch live state to "Gaming"
            set_interface_mode("manual", base_dir=base, source="test")
            set_tuning_profile("full", base_dir=base, source="test")
            apply_human_setting(key="text_size", value="normal", base_dir=base, source="test")
            apply_human_setting(key="warm_screen", value=False, base_dir=base, source="test")
            apply_human_setting(key="quiet_mode", value=False, base_dir=base, source="test")

            saved_g = save_workspace("Gaming", note="Evening match", base_dir=base, home_dir=home)
            self.assertTrue(saved_g["ok"])

            listed = list_workspaces(base_dir=base)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 2)
            self.assertEqual(listed["last_active"], "Gaming")
            self.assertFalse(listed["can_undo"])

            # Resume Study -> verifies real state updates across all 3 subsystems
            resumed = resume_workspace("Study", base_dir=base)
            self.assertTrue(resumed["ok"], resumed)
            self.assertIn("Picked up where you left off in Study", resumed["message"])
            self.assertTrue(resumed["can_undo"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "hybrid")
            self.assertEqual(get_tuning_profile(base_dir=base)["profile"], "eco")
            hs_now = get_human_settings(base_dir=base)["settings"]
            self.assertEqual(hs_now["text_size"], "large")
            self.assertTrue(hs_now["warm_screen"])
            self.assertTrue(hs_now["quiet_mode"])

            # Resume "last" -> resumes Study (last_active)
            res_last = resume_workspace("last", base_dir=base)
            self.assertTrue(res_last["ok"])
            self.assertEqual(res_last["workspace"]["name"], "Study")

            # Now switch back to Gaming, then Undo -> should restore Study
            res_g = resume_workspace("Gaming", base_dir=base)
            self.assertTrue(res_g["ok"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "manual")
            self.assertEqual(get_tuning_profile(base_dir=base)["profile"], "full")
            self.assertFalse(get_human_settings(base_dir=base)["settings"]["warm_screen"])

            undone = undo_workspace_switch(base_dir=base)
            self.assertTrue(undone["ok"], undone)
            self.assertFalse(undone["can_undo"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "hybrid")
            self.assertEqual(get_tuning_profile(base_dir=base)["profile"], "eco")
            hs_reverted = get_human_settings(base_dir=base)["settings"]
            self.assertEqual(hs_reverted["text_size"], "large")
            self.assertTrue(hs_reverted["warm_screen"])
            self.assertTrue(hs_reverted["quiet_mode"])

            # Second undo has nothing left
            undone2 = undo_workspace_switch(base_dir=base)
            self.assertFalse(undone2["ok"])
            self.assertEqual(undone2["error"], "nothing_to_undo")

    def test_allowlist_and_two_step_delete_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            (home / "Documents").mkdir(parents=True, exist_ok=True)
            (home / ".ssh").mkdir(parents=True, exist_ok=True)
            (home / "Documents" / ".secret_dir").mkdir(parents=True, exist_ok=True)
            outside = root / "outside_dir"
            outside.mkdir(parents=True, exist_ok=True)
            escape_link = home / "Documents" / "escape_link"
            escape_link.symlink_to(outside)

            for bad_folder in (
                home / ".ssh",
                Path("/etc"),
                home / "Documents" / ".secret_dir",
                escape_link,
                "~/Documents; rm -rf /",
            ):
                res = save_workspace("Bad", folder=bad_folder, base_dir=base, home_dir=home)
                self.assertFalse(res["ok"], f"Expected refusal for {bad_folder}")
                self.assertEqual(res["error"], "folder_refused")

            # Two-step delete enforcement
            self.assertTrue(save_workspace("Work", base_dir=base, home_dir=home)["ok"])
            self.assertTrue(save_workspace("Focus", base_dir=base, home_dir=home)["ok"])

            # Missing token refused
            d0 = delete_workspace("Work", confirm_token=None, base_dir=base)
            self.assertFalse(d0["ok"])
            self.assertTrue(d0["needs_confirm"])

            # Request token for Work
            req = request_delete_workspace("Work", base_dir=base)
            self.assertTrue(req["ok"])
            self.assertTrue(req["needs_confirm"])
            tok = req["confirm_token"]

            # Token bound to Work must NOT delete Focus
            d_wrong = delete_workspace("Focus", confirm_token=tok, base_dir=base)
            self.assertFalse(d_wrong["ok"])
            self.assertEqual(d_wrong["error"], "invalid_confirm_token")

            # Valid token deletes Work
            d_ok = delete_workspace("Work", confirm_token=tok, base_dir=base)
            self.assertTrue(d_ok["ok"])
            self.assertEqual(d_ok["deleted"], "Work")

            # Replay of consumed token fails
            d_replay = delete_workspace("Work", confirm_token=tok, base_dir=base)
            self.assertFalse(d_replay["ok"])


class TestHumanFileFinder(unittest.TestCase):
    def test_query_parser_and_safe_search(self) -> None:
        p1 = parse_file_query("find the PDF I downloaded this week")
        self.assertEqual(p1["category"], "pdf")
        self.assertEqual(p1["folder_hint"], "Downloads")
        self.assertEqual(p1["time_window"], "this_week")

        p2 = parse_file_query("where is my budget spreadsheet?")
        self.assertEqual(p2["category"], "spreadsheet")
        self.assertIn("budget", p2["keywords"])

        p3 = parse_file_query("show my biggest videos")
        self.assertEqual(p3["category"], "video")
        self.assertEqual(p3["sort_by"], "largest")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            for sub in ("Documents", "Downloads", "Pictures", "Videos", ".ssh"):
                (home / sub).mkdir(parents=True, exist_ok=True)
            (home / "Documents" / ".hidden").mkdir(parents=True, exist_ok=True)
            outside = root / "outside"
            outside.mkdir(parents=True, exist_ok=True)

            now = time.time()
            # 1. Recent PDF in Downloads (2 days ago)
            pdf = home / "Downloads" / "invoice_alex.pdf"
            pdf.write_bytes(b"%PDF-1.4 sample" * 20)
            os.utime(pdf, (now - 2 * 86400, now - 2 * 86400))

            # 2. Old PDF in Downloads (45 days ago)
            old_pdf = home / "Downloads" / "old_manual.pdf"
            old_pdf.write_bytes(b"%PDF-1.4 old")
            os.utime(old_pdf, (now - 45 * 86400, now - 45 * 86400))

            # 3. Budget spreadsheet in Documents
            sheet = home / "Documents" / "budget_2026.csv"
            sheet.write_text("item,amount\nrent,1000\n", encoding="utf-8")
            os.utime(sheet, (now - 3600, now - 3600))

            # 4. Photo from yesterday
            photo = home / "Pictures" / "sunset.jpg"
            photo.write_bytes(b"\xff\xd8\xff" + b"0" * 500)
            os.utime(photo, (now - 86400, now - 86400))

            # 5. Two videos of different sizes
            small_vid = home / "Videos" / "clip_small.mp4"
            big_vid = home / "Videos" / "movie_big.mp4"
            small_vid.write_bytes(b"0" * 2048)
            big_vid.write_bytes(b"0" * 32768)

            # 6. Hidden & secret & symlink-escape traps (MUST NEVER APPEAR)
            (home / ".ssh" / "id_rsa.pdf").write_text("PRIVATE KEY", encoding="utf-8")
            (home / "Documents" / ".hidden" / "secret_budget.csv").write_text("secret", encoding="utf-8")
            (home / "Downloads" / ".env").write_text("TOKEN=secret", encoding="utf-8")
            outside_file = outside / "leaked.pdf"
            outside_file.write_bytes(b"%PDF-1.4 leaked")
            (home / "Downloads" / "escape.pdf").symlink_to(outside_file)

            # Search: PDF downloaded this week
            r_pdf = find_human_files(
                "find the PDF I downloaded this week",
                home_dir=home,
                base_dir=base,
                now_ts=now,
            )
            self.assertTrue(r_pdf["ok"])
            names = [m["name"] for m in r_pdf["matches"]]
            self.assertEqual(names, ["invoice_alex.pdf"])
            self.assertNotIn("old_manual.pdf", names)
            self.assertNotIn("escape.pdf", names)
            self.assertNotIn("leaked.pdf", names)
            self.assertNotIn("id_rsa.pdf", names)
            self.assertTrue(r_pdf["matches"][0]["next_step"])

            # Search: budget spreadsheet
            r_sheet = find_human_files(
                "where is my budget spreadsheet?",
                home_dir=home,
                base_dir=base,
                now_ts=now,
            )
            self.assertEqual([m["name"] for m in r_sheet["matches"]], ["budget_2026.csv"])

            # Search: photos from yesterday
            r_photo = find_human_files(
                "photos from yesterday",
                home_dir=home,
                base_dir=base,
                now_ts=now,
            )
            self.assertEqual([m["name"] for m in r_photo["matches"]], ["sunset.jpg"])

            # Search: biggest videos
            r_vid = find_human_files(
                "show my biggest videos",
                home_dir=home,
                base_dir=base,
                now_ts=now,
            )
            self.assertEqual([m["name"] for m in r_vid["matches"]], ["movie_big.mp4", "clip_small.mp4"])


class TestHttpCliRouterChromeAndQuality(unittest.TestCase):
    def test_http_api_auth_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            (home / "Downloads").mkdir(parents=True, exist_ok=True)
            pdf = home / "Downloads" / "guide_alex.pdf"
            pdf.write_bytes(b"%PDF-1.4 hello")

            srv = BreathShellServer(base_dir=base, user_root=home, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # Missing token rejected
                st_unauth, _ = _http_json(host, port, "POST", "/api/workspaces/save", {"name": "Study"}, with_token=False)
                self.assertEqual(st_unauth, 403)

                # Save Study with allowed folder
                st_s, d_s = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/workspaces/save",
                    {"name": "Study", "note": "Focus reading", "folder": str(home / "Downloads")},
                )
                self.assertEqual(st_s, 200)
                self.assertTrue(d_s["ok"])

                # Save with forbidden folder rejected
                st_bad, _ = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/workspaces/save",
                    {"name": "Bad", "folder": "/etc"},
                )
                self.assertEqual(st_bad, 400)

                # GET /api/workspaces returns BOTH legacy fields and smart_workspaces
                st_g, d_g = _http_json(host, port, "GET", "/api/workspaces")
                self.assertEqual(st_g, 200)
                self.assertTrue(d_g["ok"])
                self.assertIn("mode", d_g)
                self.assertEqual(len(d_g["smart_workspaces"]), 1)
                self.assertEqual(d_g["last_active"], "Study")

                # Resume + Undo
                st_r, d_r = _http_json(host, port, "POST", "/api/workspaces/resume", {"name": "Study"})
                self.assertEqual(st_r, 200)
                self.assertTrue(d_r["can_undo"])
                st_u, d_u = _http_json(host, port, "POST", "/api/workspaces/undo", {})
                self.assertEqual(st_u, 200)
                self.assertTrue(d_u["undone"])

                # Two-step delete
                st_d1, d_d1 = _http_json(host, port, "POST", "/api/workspaces/delete", {"name": "Study"})
                self.assertEqual(st_d1, 200)
                self.assertTrue(d_d1["needs_confirm"])
                tok = d_d1["confirm_token"]
                st_d2, d_d2 = _http_json(host, port, "POST", "/api/workspaces/delete", {"name": "Study", "confirm_token": tok})
                self.assertEqual(st_d2, 200)
                self.assertEqual(d_d2["deleted"], "Study")

                # File finder over HTTP
                st_f, d_f = _http_json(host, port, "POST", "/api/files/find", {"query": "find the PDF I downloaded this week"})
                self.assertEqual(st_f, 200)
                self.assertEqual([m["name"] for m in d_f["matches"]], ["guide_alex.pdf"])
            finally:
                srv.stop()

    def test_cli_commands_and_import_speed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_backup = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            try:
                p = build_parser()
                for argv in (
                    ["resume", "--save", "Study", "--note", "Reading", "--json"],
                    ["resume", "--list", "--json"],
                    ["resume", "Study", "--json"],
                    ["resume", "--undo", "--json"],
                    ["find", "recent", "documents", "--json"],
                ):
                    ns = p.parse_args(argv)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = ns.func(ns)
                    self.assertEqual(rc, 0, f"CLI failed for {argv}: {buf.getvalue()}")
                    parsed = json.loads(buf.getvalue())
                    self.assertTrue(parsed.get("ok"), f"CLI JSON not ok for {argv}: {parsed}")
            finally:
                if env_backup is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = env_backup

        # CLI import latency <= 80 ms
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ms = float(proc.stdout.strip().splitlines()[-1])
        self.assertLessEqual(ms, 80.0, f"CLI import took {ms:.2f} ms (> 80 ms)")

    def test_chat_router_intents_and_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Regression: generic "find my files about taxes" stays on files_search
            r_tax = route_chat_message("find my files about taxes", base_dir=base)
            self.assertEqual(r_tax.intent, "files_search")

            # Regression: "pick up where I left off" with no smart workspace stays on resume_status
            r_empty = route_chat_message("pick up where I left off", base_dir=base)
            self.assertEqual(r_empty.intent, "resume_status")

            # Smart workspace intents
            r_save = route_chat_message("save my workspace as Study", base_dir=base)
            self.assertEqual(r_save.intent, "smart_workspace_save")
            self.assertTrue(r_save.data["mutated"])

            r_sw = route_chat_message("switch to Study workspace", base_dir=base)
            self.assertEqual(r_sw.intent, "smart_workspace_resume")
            self.assertIn("Picked up where you left off in Study", r_sw.reply)

            r_pu = route_chat_message("pick up where i left off", base_dir=base)
            self.assertEqual(r_pu.intent, "smart_workspace_resume")

            r_undo = route_chat_message("undo workspace switch", base_dir=base)
            self.assertEqual(r_undo.intent, "smart_workspace_undo")

            # Everyday file finder intents
            r_pdf = route_chat_message("find the pdf I downloaded this week", base_dir=base)
            self.assertEqual(r_pdf.intent, "human_file_find")
            r_vid = route_chat_message("show my biggest videos", base_dir=base)
            self.assertEqual(r_vid.intent, "human_file_find")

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
            (home / "Downloads").mkdir(parents=True, exist_ok=True)
            (home / "Downloads" / "project_notes.pdf").write_bytes(b"%PDF-1.4 hi")

            srv = BreathShellServer(base_dir=base, user_root=home, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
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

                # Verify 12 tabs and 0 eager /api/workspaces or /api/files/find fetches on initial page load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [u for u in init["fetches"] if "/api/workspaces" in u or "/api/files/find" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Confirm smart workspace list still shows lazy placeholder before opening Rewind tab
                placeholder = cdp.eval_js('document.getElementById("cc-smart-ws-list").textContent')
                self.assertIn("Open Rewind", placeholder)

                # Open Control Center and switch to Rewind & Focus tab
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                # The badge reads "0 saved" before the lazy load, so wait until the
                # placeholder is replaced by the loaded list.
                cdp.eval_js(
                    _wait_js(
                        '!document.getElementById("cc-smart-ws-list").textContent.includes("Open Rewind")',
                        "true",
                    )
                )

                # Save workspace with XSS payload in note -> verify DOM safety
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-smart-ws-name").value = "Study";
                      document.getElementById("cc-smart-ws-note").value = '<img src=x onerror="window.__xss=1">';
                      document.getElementById("cc-smart-ws-save-btn").click();
                    })()"""
                )
                ws_text = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-smart-ws-list").textContent.includes("Study")',
                        'document.getElementById("cc-smart-ws-list").textContent',
                    )
                )
                self.assertIn("Study", ws_text)
                self.assertIn("<img src=x", ws_text)
                self.assertIsNone(cdp.eval_js("window.__xss || null"))

                # Resume + Undo in UI
                cdp.eval_js("""document.querySelector('[data-smart-ws-resume="Study"]').click()""")
                undo_enabled = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-smart-ws-undo-btn").disabled === false',
                        "true",
                    )
                )
                self.assertTrue(undo_enabled)

                cdp.eval_js('document.getElementById("cc-smart-ws-undo-btn").click()')
                undo_done = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-smart-ws-undo-btn").disabled === true',
                        "true",
                    )
                )
                self.assertTrue(undo_done)

                # Everyday file finder in UI
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-human-finder-input").value = "find the PDF I downloaded this week";
                      document.getElementById("cc-human-finder-btn").click();
                    })()"""
                )
                finder_text = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-human-finder-results").textContent.includes("project_notes.pdf")',
                        'document.getElementById("cc-human-finder-results").textContent',
                    )
                )
                self.assertIn("project_notes.pdf", finder_text)
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                cdp.close()
                proc.terminate()
                proc.wait(timeout=5)
                srv.stop()

    def test_headless_chrome_save_immediately_after_opening_rewind_tab(self) -> None:
        """Saving right after opening Rewind & Focus, while its lazy GETs are in flight."""
        from tests.test_hybrid_mode_and_live_setup import _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        failures: list[str] = []
        iterations = 60
        for i in range(iterations):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                base = root / "sios_home"
                base.mkdir(parents=True, exist_ok=True)
                home = root / "user_home"
                (home / "Downloads").mkdir(parents=True, exist_ok=True)
                srv = BreathShellServer(base_dir=base, user_root=home, approval_verifier=StaticApprovalVerifier(approved=True))
                srv.start()
                proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
                try:
                    cdp.call(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {
                            "source": """(() => {
                              const original = window.fetch;
                              let pending = 0;
                              window.__siosPendingFetches = () => pending;
                              window.fetch = function(...args) {
                                pending += 1;
                                try {
                                  return original.apply(this, args).finally(() => { pending -= 1; });
                                } catch (err) {
                                  pending -= 1;
                                  throw err;
                                }
                              };
                            })()"""
                        },
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(
                        _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                    )
                    self.assertTrue(ready)
                    # Wait for a real condition instead of a fixed 350 ms sleep: every
                    # request started by the initial page load has finished.
                    settled = cdp.eval_js(
                        """new Promise((resolve, reject) => {
                          const start = Date.now();
                          const tick = () => {
                            if (typeof window.__siosPendingFetches === "function" && window.__siosPendingFetches() === 0) {
                              requestAnimationFrame(() => {
                                if (window.__siosPendingFetches() === 0) resolve(true);
                                else setTimeout(tick, 20);
                              });
                              return;
                            }
                            if (Date.now() - start > 10000) return reject(new Error("initial page requests did not finish"));
                            setTimeout(tick, 20);
                          };
                          setTimeout(tick, 0);
                        })"""
                    )
                    self.assertTrue(settled)
                    if i % 2 == 0:
                        # Same turn as opening the tab: the lazy GET burst is only
                        # scheduled (setTimeout 0) and has not started yet.
                        cdp.eval_js(
                            """(() => {
                              window.__siosControlCenter.openTab("rewind");
                              document.getElementById("cc-smart-ws-name").value = "Study";
                              document.getElementById("cc-smart-ws-save-btn").click();
                            })()"""
                        )
                    else:
                        # Next turn: opening the tab returns first, so its lazy GETs
                        # start before Save is clicked and are still in flight.
                        cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                        cdp.eval_js(
                            """(() => {
                              document.getElementById("cc-smart-ws-name").value = "Study";
                              document.getElementById("cc-smart-ws-save-btn").click();
                            })()"""
                        )
                    ws_text = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-smart-ws-list").textContent.includes("Study")',
                            'document.getElementById("cc-smart-ws-list").textContent + " | " + document.getElementById("cc-smart-ws-status").textContent',
                            8000,
                        )
                    )
                    if "Study" not in str(ws_text):
                        failures.append(f"iteration {i}: {ws_text}")
                finally:
                    cdp.close()
                    proc.terminate()
                    proc.wait(timeout=5)
                    srv.stop()
        self.assertEqual(failures, [], f"{len(failures)} of {iterations} immediate saves failed: {failures}")

    def test_headless_chrome_late_workspace_read_does_not_hide_saved_workspace(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            home = root / "user_home"
            (home / "Downloads").mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, user_root=home, approval_verifier=StaticApprovalVerifier(approved=True))
            srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)
                cdp.eval_js(
                    """(() => {
                      const original = window.fetch;
                      window.__originalFetch = original;
                      let hold = true;
                      window.__oldWorkspaceReady = false;
                      window.__oldWorkspaceReleased = false;
                      window.fetch = async function(url, opts) {
                        const method = String((opts && opts.method) || "GET").toUpperCase();
                        const res = await original.call(this, url, opts);
                        if (hold && method === "GET" && String(url) === "/api/workspaces") {
                          hold = false;
                          const data = await res.json();
                          window.__oldWorkspaceReady = true;
                          return {
                            ok: res.ok,
                            status: res.status,
                            json: () => new Promise((resolve) => {
                              window.__releaseOldWorkspace = () => {
                                resolve(data);
                                window.__oldWorkspaceReleased = true;
                              };
                            }),
                          };
                        }
                        return res;
                      };
                      window.__siosControlCenter.openTab("rewind");
                      return true;
                    })()"""
                )
                self.assertTrue(cdp.eval_js(_wait_js("window.__oldWorkspaceReady", "true", 8000)))
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-smart-ws-name").value = "ProjectAlpha";
                      document.getElementById("cc-smart-ws-save-btn").click();
                      return true;
                    })()"""
                )
                saved = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-smart-ws-list").textContent.includes("ProjectAlpha")',
                        'document.getElementById("cc-smart-ws-list").textContent',
                        8000,
                    )
                )
                self.assertIn("ProjectAlpha", saved)
                cdp.eval_js("(() => { window.__releaseOldWorkspace(); return true; })()")
                time.sleep(0.3)
                final = cdp.eval_js(
                    """({list: document.getElementById("cc-smart-ws-list").textContent,
                         count: document.getElementById("cc-smart-ws-count-badge").textContent,
                         released: window.__oldWorkspaceReleased})"""
                )
                self.assertTrue(final["released"])
                self.assertIn("ProjectAlpha", final["list"])
                self.assertEqual(final["count"], "1 saved")
                cdp.eval_js("(() => { window.fetch = window.__originalFetch; return true; })()")
                time.sleep(0.4)
                cdp.eval_js(
                    """(() => {
                      const original = window.fetch;
                      window.__getDoneAt = null;
                      window.__postStartedAt = null;
                      window.fetch = async function(url, opts) {
                        const method = String((opts && opts.method) || "GET").toUpperCase();
                        if (method === "POST" && String(url) === "/api/workspaces/save") {
                          window.__postStartedAt = performance.now();
                        }
                        const res = await original.call(this, url, opts);
                        if (method === "GET" && String(url) === "/api/workspaces" && window.__getDoneAt === null) {
                          window.__getDoneAt = performance.now();
                          setTimeout(() => {
                            document.getElementById("cc-smart-ws-name").value = "Alex";
                            document.getElementById("cc-smart-ws-save-btn").click();
                          }, 0);
                        }
                        return res;
                      };
                      window.__siosControlCenter.refreshActiveTab();
                      return true;
                    })()"""
                )
                second = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-smart-ws-list").textContent.includes("Alex")',
                        'document.getElementById("cc-smart-ws-list").textContent',
                        8000,
                    )
                )
                self.assertIn("Alex", second)
                timing = cdp.eval_js("""({get: window.__getDoneAt, post: window.__postStartedAt})""")
                self.assertIsNotNone(timing["get"])
                self.assertIsNotNone(timing["post"])
                self.assertGreaterEqual(timing["post"] - timing["get"], 200)
            finally:
                cdp.close()
                proc.terminate()
                proc.wait(timeout=5)
                srv.stop()

    def test_python310_ast_function_length_and_manifest(self) -> None:
        files = [
            Path("src/sios/core/smart_resume.py"),
            Path("src/sios/core/human_finder.py"),
            Path("src/sios/ui/resume_finder_api.py"),
            Path("src/sios/resume/cli.py"),
        ]
        for rel in files:
            src = rel.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(rel), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines (> 250)")

        res = verify_protected_core()
        self.assertTrue(res.get("healthy"), f"Protected core manifest unhealthy: {res}")
        self.assertEqual(len(res.get("mismatches") or []), 0)


if __name__ == "__main__":
    unittest.main()
