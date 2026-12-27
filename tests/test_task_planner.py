"""Unit, API, security, CLI, chat-router, and headless-Chrome tests for Upgrade 26 (ADR 0100)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sios.core.chat_router import route_chat_message
from sios.core.task_planner import (
    build_task_plan,
    execute_plan,
    list_recent_plans,
    undo_last_plan,
    undo_plan,
)
from sios.core.workspace_mode import get_interface_mode, set_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from sios.workspace.modes import WorkspaceStore


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    host: str = "127.0.0.1",
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Origin": f"http://{host}:{url.split(':')[2].split('/')[0]}"}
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
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _approve_token(base_url: str, token: str, action: str, target: str, summary: str = "test") -> str:
    st, ch = _http_json(
        f"{base_url}/api/confirm/challenge",
        method="POST",
        body={"action": action, "target": target, "summary": summary},
        token=token,
    )
    assert st == 200, f"challenge failed: {st} {ch}"
    st2, app = _http_json(
        f"{base_url}/api/confirm/approve",
        method="POST",
        body={"challenge_id": ch["challenge_id"]},
        token=token,
        extra_headers={"X-SiOS-Confirm": "1"},
    )
    assert st2 == 200, f"approve failed: {st2} {app}"
    return str(app["approval_token"])


class TestTaskPlannerCore(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._td.name)
        self.base = self.root / "sios_home"
        self.home = self.root / "home_alex"
        self.base.mkdir()
        for folder in ("Documents", "Downloads", "Pictures", "Music", "Videos", "Desktop"):
            (self.home / folder).mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_organize_downloads_and_find_large_files_with_one_click_undo(self) -> None:
        dl = self.home / "Downloads"
        f_pdf = dl / "notes.pdf"
        f_png = dl / "banner.png"
        f_hidden = dl / ".secret_dotfile"
        f_pdf.write_bytes(b"a" * 4096)
        f_png.write_bytes(b"b" * 16384)
        f_hidden.write_text("keep-me", encoding="utf-8")

        plan = build_task_plan(
            "organize Downloads and find large files",
            base_dir=self.base,
            home_dir=self.home,
        )
        self.assertEqual(plan.category, "organize")
        self.assertTrue(plan.requires_confirmation)
        self.assertTrue(plan.reversible)
        self.assertEqual(len(plan.steps), 2)
        # Dry-run preview must not touch files
        self.assertTrue(f_pdf.exists() and f_png.exists())

        with self.assertRaises(PermissionError):
            execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=False)

        done = execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=True)
        self.assertEqual(done.status, "done")
        self.assertTrue(done.undo_available)
        self.assertTrue((dl / "Documents" / "notes.pdf").is_file())
        self.assertTrue((dl / "Images" / "banner.png").is_file())
        # Hidden file must remain untouched
        self.assertTrue(f_hidden.is_file())
        self.assertIn("banner.png", done.steps[1].detail)

        # One-click undo restores everything cleanly
        undone = undo_plan(done.plan_id, base_dir=self.base, home_dir=self.home)
        self.assertTrue(undone["ok"])
        self.assertTrue(f_pdf.is_file())
        self.assertTrue(f_png.is_file())
        self.assertFalse((dl / "Documents").exists())
        self.assertFalse((dl / "Images").exists())

    def test_focus_mode_plan_and_undo_restores_prior_interface_mode(self) -> None:
        set_interface_mode("hybrid", self.base, source="test")
        plan = build_task_plan("set up focus mode", base_dir=self.base, home_dir=self.home)
        self.assertEqual(plan.category, "focus")
        self.assertTrue(plan.requires_confirmation)
        self.assertEqual(len(plan.steps), 3)

        done = execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=True)
        self.assertEqual(done.status, "done")
        self.assertTrue(done.undo_available)
        self.assertEqual(get_interface_mode(self.base)["mode"], "talk")

        undone = undo_last_plan(base_dir=self.base, home_dir=self.home)
        self.assertTrue(undone["ok"])
        self.assertEqual(get_interface_mode(self.base)["mode"], "hybrid")

    def test_project_workspace_creation_and_undo(self) -> None:
        plan = build_task_plan("prepare a workspace for ProjectAlpha", base_dir=self.base, home_dir=self.home)
        self.assertEqual(plan.category, "workspace")
        self.assertTrue(plan.requires_confirmation)
        self.assertTrue(plan.reversible)

        done = execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=True)
        self.assertEqual(done.status, "done")
        self.assertTrue((self.home / "Documents" / "ProjectAlpha").is_dir())
        ws_names = [w.get("name") for w in WorkspaceStore(base_dir=self.base).list_workspaces()]
        self.assertIn("ProjectAlpha", ws_names)

        undone = undo_plan(done.plan_id, base_dir=self.base, home_dir=self.home)
        self.assertTrue(undone["ok"])
        self.assertFalse((self.home / "Documents" / "ProjectAlpha").exists())
        ws_names_after = [w.get("name") for w in WorkspaceStore(base_dir=self.base).list_workspaces()]
        self.assertNotIn("ProjectAlpha", ws_names_after)

    def test_open_anything_friendly_recovery_no_silent_install(self) -> None:
        for req, expected_word in (
            ("open setup.exe", "Wine"),
            ("open archive.dmg", "Mac"),
            ("run app.AppImage", "AppImage"),
            ("play video.mkv", "video"),
        ):
            plan = build_task_plan(req, base_dir=self.base, home_dir=self.home)
            self.assertEqual(plan.category, "open_anything", req)
            self.assertFalse(plan.requires_confirmation, req)
            done = execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=False)
            self.assertEqual(done.status, "done", req)
            combined = (done.summary + " " + " ".join(s.description + " " + s.detail for s in done.steps)).lower()
            self.assertIn(expected_word.lower(), combined, req)
            self.assertNotIn("traceback", combined)

    def test_security_blocks_hidden_and_secret_paths_and_symlinks(self) -> None:
        (self.home / ".config" / "app").mkdir(parents=True)
        (self.home / ".config" / "app" / "settings.ini").write_text("x=1", encoding="utf-8")
        (self.home / ".ssh").mkdir()
        secret_key = self.home / ".ssh" / "id_rsa"
        secret_key.write_text("PRIVATE KEY", encoding="utf-8")
        env_file = self.home / ".env"
        env_file.write_text("API_KEY=secret", encoding="utf-8")

        for malicious in (
            "clean up ~/.config by type",
            "organize ~/.ssh",
            "open ~/.env",
            "clean up /etc/passwd",
        ):
            plan = build_task_plan(malicious, base_dir=self.base, home_dir=self.home)
            self.assertEqual(plan.status, "blocked", malicious)
            self.assertEqual(plan.category, "blocked", malicious)
            done = execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=True)
            self.assertEqual(done.status, "blocked", malicious)

        # Symlink inside Downloads pointing to ~/.ssh/id_rsa must never be moved!
        dl = self.home / "Downloads"
        sym = dl / "innocent.txt"
        sym.symlink_to(secret_key)
        plan = build_task_plan("clean up my Downloads by type", base_dir=self.base, home_dir=self.home)
        execute_plan(plan.plan_id, base_dir=self.base, home_dir=self.home, confirmed=True)
        self.assertTrue(sym.is_symlink())
        self.assertTrue(secret_key.is_file())
        self.assertFalse((dl / "Documents" / "innocent.txt").exists())


class TestTaskPlannerAPIAndRouterAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._td.name) / "sios_home"
        self.base.mkdir()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_http_api_token_and_two_step_confirm_and_undo(self) -> None:
        srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        host, port = srv.start()
        base_url = f"http://{host}:{port}"
        tok = srv.session_token
        try:
            # Without token -> 403
            st_no, _ = _http_json(f"{base_url}/api/plan/recent?limit=5", token=None)
            self.assertEqual(st_no, 403)
            st_no2, _ = _http_json(f"{base_url}/api/plan/preview", method="POST", body={"request": "set up focus mode"}, token=None)
            self.assertEqual(st_no2, 403)

            # Preview mutating plan
            st, prev = _http_json(
                f"{base_url}/api/plan/preview",
                method="POST",
                body={"request": "set up focus mode"},
                token=tok,
            )
            self.assertEqual(st, 200)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["requires_confirmation"])
            pid = prev["plan_id"]

            # Execute without confirm_token -> 403
            st_unconf, err = _http_json(
                f"{base_url}/api/plan/execute",
                method="POST",
                body={"plan_id": pid},
                token=tok,
            )
            self.assertEqual(st_unconf, 403)
            self.assertTrue(err.get("requires_confirmation"))

            # Execute with valid two-step token -> 200
            set_interface_mode("hybrid", self.base, source="test")
            ctok = _approve_token(base_url, tok, "plan_execute", pid)
            st_ok, ran = _http_json(
                f"{base_url}/api/plan/execute",
                method="POST",
                body={"plan_id": pid, "confirm_token": ctok},
                token=tok,
            )
            self.assertEqual(st_ok, 200)
            self.assertTrue(ran["ok"])
            self.assertTrue(ran["undo_available"])
            self.assertEqual(get_interface_mode(self.base)["mode"], "talk")

            # Read-only plan runs without confirm_token
            st_ro, ro_prev = _http_json(
                f"{base_url}/api/plan/preview",
                method="POST",
                body={"request": "open setup.exe"},
                token=tok,
            )
            self.assertEqual(st_ro, 200)
            self.assertFalse(ro_prev["requires_confirmation"])
            st_ro_ex, ro_ran = _http_json(
                f"{base_url}/api/plan/execute",
                method="POST",
                body={"plan_id": ro_prev["plan_id"]},
                token=tok,
            )
            self.assertEqual(st_ro_ex, 200)
            self.assertTrue(ro_ran["ok"])

            # Undo requires confirm token
            st_u0, _ = _http_json(f"{base_url}/api/plan/undo", method="POST", body={"plan_id": pid}, token=tok)
            self.assertEqual(st_u0, 403)
            utok = _approve_token(base_url, tok, "plan_undo", pid)
            st_u1, undone = _http_json(
                f"{base_url}/api/plan/undo",
                method="POST",
                body={"plan_id": pid, "confirm_token": utok},
                token=tok,
            )
            self.assertEqual(st_u1, 200)
            self.assertTrue(undone["ok"])
            self.assertEqual(get_interface_mode(self.base)["mode"], "hybrid")

            # Recent plans endpoint
            st_rec, rec = _http_json(f"{base_url}/api/plan/recent?limit=10", token=tok)
            self.assertEqual(st_rec, 200)
            self.assertGreaterEqual(rec["count"], 2)
        finally:
            srv.stop()

    def test_chat_router_intents_and_legacy_preservation(self) -> None:
        r_focus = route_chat_message("set up focus mode", base_dir=self.base)
        self.assertTrue(r_focus.handled)
        self.assertEqual(r_focus.intent, "task_plan_preview")
        self.assertIn("plan", r_focus.data)

        r_recent = route_chat_message("show recent plans", base_dir=self.base)
        self.assertTrue(r_recent.handled)
        self.assertEqual(r_recent.intent, "task_plan_recent")

        r_undo = route_chat_message("undo last plan", base_dir=self.base)
        self.assertTrue(r_undo.handled)
        self.assertEqual(r_undo.intent, "task_plan_undo_preview")

        # Legacy contracts preserved
        self.assertEqual(route_chat_message("clean up my downloads", base_dir=self.base).intent, "files_cleanup_preview")
        self.assertEqual(route_chat_message("switch to focus mode", base_dir=self.base).intent, "workspace_mode")
        self.assertFalse(route_chat_message("open VLC.dmg", base_dir=self.base).handled)

    def test_cli_plan_preview_execute_undo(self) -> None:
        env = dict(os.environ)
        env["SIOS_HOME"] = str(self.base)
        env["HOME"] = str(self.base.parent)
        env["PYTHONPATH"] = str(SRC)
        (self.base.parent / "Documents").mkdir(exist_ok=True)

        p1 = subprocess.run(
            [sys.executable, "-m", "sios", "plan", "prepare a workspace for ProjectAlpha", "--dry-run", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        d1 = json.loads(p1.stdout)
        self.assertTrue(d1["ok"])
        self.assertFalse((self.base.parent / "Documents" / "ProjectAlpha").exists())

        p2 = subprocess.run(
            [sys.executable, "-m", "sios", "plan", "prepare a workspace for ProjectAlpha", "--execute", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertTrue(d2["plan"]["undo_available"])
        self.assertTrue((self.base.parent / "Documents" / "ProjectAlpha").is_dir())

        p3 = subprocess.run(
            [sys.executable, "-m", "sios", "plan", "--undo", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        d3 = json.loads(p3.stdout)
        self.assertTrue(d3["ok"])
        self.assertFalse((self.base.parent / "Documents" / "ProjectAlpha").exists())

    def test_protected_core_manifest_healthy(self) -> None:
        report = verify_protected_core(root=ROOT)
        self.assertTrue(report["healthy"], f"manifest mismatches: {report.get('mismatches')}")


class TestTaskPlannerHeadlessChrome(unittest.TestCase):
    def test_inline_step_card_run_and_undo_desktop_and_mobile(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            VIEWPORTS,
            _FETCH_LOG,
            _OVERFLOW,
            _find_chrome,
            _open_cdp_session,
            _wait_js,
        )

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("No headless Chromium/Chrome binary available")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    set_interface_mode("hybrid", base, source="test")
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.35)

                    # 0 eager /api/plan/ fetches, 13 tabs, 0 overflow
                    init = cdp.eval_js(
                        '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                        'tabs: document.querySelectorAll(".cc-tab").length, ' + _OVERFLOW + '}))()'
                    )
                    eager_plan = [u for u in init["fetches"] if "/api/plan/" in u]
                    self.assertEqual(eager_plan, [], f"{label}: eager plan fetches {eager_plan}")
                    self.assertEqual(init["tabs"], 12, f"{label}: tab count changed")
                    self.assertLessEqual(init["overflow"], 1, f"{label}: overflow on load")

                    # Submit multi-step request -> inline Step Card renders
                    cdp.eval_js(
                        '(() => { const i = document.getElementById("chat-input"); '
                        'i.value = "set up focus mode"; '
                        'document.getElementById("chat-form").dispatchEvent(new Event("submit", {cancelable: true})); })()'
                    )
                    card_shown = cdp.eval_js(_wait_js(
                        '!document.getElementById("plan-card-host").hidden && document.getElementById("plan-run-btn")',
                        '(() => ({steps: document.querySelectorAll(".plan-step-row").length, '
                        'status: document.querySelector(".plan-card").getAttribute("data-plan-status"), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertEqual(card_shown["steps"], 3, f"{label}: {card_shown}")
                    self.assertEqual(card_shown["status"], "preview")
                    self.assertLessEqual(card_shown["overflow"], 1, f"{label}: overflow with plan card")

                    # Click Run plan -> 2-step confirmation modal opens -> Approve -> Done + Undo button appears
                    cdp.eval_js('document.getElementById("plan-run-btn").click()')
                    modal_open = cdp.eval_js(_wait_js('!document.getElementById("cc-confirm-modal").hidden', "true"))
                    self.assertTrue(modal_open, f"{label}: confirm modal did not open")
                    cdp.eval_js('document.getElementById("cc-confirm-approve-btn").click()')
                    ran = cdp.eval_js(_wait_js(
                        'document.querySelector(".plan-card") && document.querySelector(".plan-card").getAttribute("data-plan-status") === "done" && document.getElementById("plan-undo-btn")',
                        '(() => ({status: document.querySelector(".plan-card").getAttribute("data-plan-status"), '
                        'hasUndo: Boolean(document.getElementById("plan-undo-btn"))}))()'
                    ))
                    self.assertEqual(ran["status"], "done", f"{label}: {ran}")
                    self.assertTrue(ran["hasUndo"])
                    self.assertEqual(get_interface_mode(base)["mode"], "talk")

                    # Click Undo -> confirm -> Undone + mode restored to hybrid
                    cdp.eval_js('document.getElementById("plan-undo-btn").click()')
                    modal_open2 = cdp.eval_js(_wait_js('!document.getElementById("cc-confirm-modal").hidden', "true"))
                    self.assertTrue(modal_open2, f"{label}: undo confirm modal did not open")
                    cdp.eval_js('document.getElementById("cc-confirm-approve-btn").click()')
                    undone = cdp.eval_js(_wait_js(
                        'document.querySelector(".plan-card") && document.querySelector(".plan-card").getAttribute("data-plan-status") === "undone"',
                        'document.querySelector(".plan-card").getAttribute("data-plan-status")'
                    ))
                    self.assertEqual(undone, "undone", f"{label}: undo did not complete")
                    self.assertEqual(get_interface_mode(base)["mode"], "hybrid")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors {cdp.page_errors}")
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
