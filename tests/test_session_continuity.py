"""Unit, API, CLI, Chat Router, Orchestrator, Rewind Hub & Chrome tests for Upgrade 50 (ADR 0124)."""

from __future__ import annotations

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
from pathlib import Path

from sios.core.app_concierge import list_pinned_apps, pin_app
from sios.core.chat_router import route_chat_message
from sios.core.focus_shield import get_focus_status, start_focus_session
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.quick_notes import add_note, toggle_note_pin
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.core.session_continuity import (
    CONTINUITY_FILENAME,
    apply_restore,
    capture_moment,
    delete_moment,
    get_resume_brief,
    list_moments,
    preview_restore,
    undo_restore,
)
from sios.core.workspace_mode import get_interface_mode, set_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer
from tests.helpers import fetch_session_token


def _http_json(
    host: str,
    port: int,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    token: str | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if token:
        headers["X-SiOS-Token"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return err.code, payload


def _wait_js(cond: str, expr: str, timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"const t0 = Date.now();"
        f"const tick = () => {{"
        f"try {{ if ({cond}) return resolve({expr}); }} catch (e) {{}}"
        f"if (Date.now() - t0 > {timeout_ms}) return reject(new Error('timeout waiting for ' + {json.dumps(cond)}));"
        f"setTimeout(tick, 60);"
        f"}}; tick(); }})"
    )


class TestSessionContinuity(unittest.TestCase):
    def test_capture_scrubbing_perms_brief_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "home"
            base.mkdir()
            home.mkdir()

            empty_brief = get_resume_brief(sios_home=base)
            self.assertTrue(empty_brief["ok"])
            self.assertFalse(empty_brief["has_moment"])
            self.assertIn("No work moments saved yet", empty_brief["plain_summary"])

            set_interface_mode("hybrid", base_dir=base)
            pin_app("VLC", sios_home=base)
            note_res = add_note("Draft ProjectAlpha outline", sios_home=base)
            toggle_note_pin(note_res["note"]["id"], sios_home=base)

            cap = capture_moment(
                label="Writing report with ghp_1234567890abcdef and sk-secretkey999",
                note="Bearer superSecretToken123 password=mysecretpass token=abc12345",
                workspace="/etc/shadow",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(cap["ok"])
            mom = cap["moment"]
            self.assertEqual(mom["mode"], "hybrid")
            self.assertIn("VLC", mom["apps"])
            self.assertEqual(mom["pinned_note_count"], 1)
            self.assertEqual(mom["workspace"], "")
            self.assertNotIn("ghp_1234567890abcdef", mom["label"])
            self.assertNotIn("sk-secretkey999", mom["label"])
            self.assertNotIn("superSecretToken123", mom["note"])
            self.assertNotIn("mysecretpass", mom["note"])
            self.assertNotIn("abc12345", mom["note"])
            self.assertIn("[REDACTED]", mom["label"])
            self.assertIn("[REDACTED]", mom["note"])

            store_path = base / CONTINUITY_FILENAME
            self.assertTrue(store_path.is_file())
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)

            brief = get_resume_brief(sios_home=base)
            self.assertTrue(brief["has_moment"])
            self.assertIn("Hybrid mode", brief["plain_summary"])
            self.assertIn("1 pinned app", brief["plain_summary"])

            listed = list_moments(limit=5, sios_home=base)
            self.assertEqual(listed["total_count"], 1)

            deleted = delete_moment(mom["id"], sios_home=base)
            self.assertTrue(deleted["ok"])
            self.assertEqual(deleted["remaining_count"], 0)

    def test_preview_apply_token_validation_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            set_interface_mode("hybrid", base_dir=base)
            start_focus_session(minutes=25, preset="quiet", label="Deep study", sios_home=base)
            cap = capture_moment(
                label="Study session",
                mode="hybrid",
                apps=["Firefox", "LibreOffice"],
                sios_home=base,
            )
            mid = cap["moment"]["id"]

            # Change live state so restore actually has changes to apply
            set_interface_mode("talk", base_dir=base)
            from sios.core.focus_shield import stop_focus_session

            stop_focus_session(reason="test", sios_home=base)

            # Missing or wrong token rejected
            bad1 = apply_restore(mid, "", sios_home=base)
            self.assertFalse(bad1["ok"])
            self.assertEqual(bad1["error"], "confirm_token_required")

            bad2 = apply_restore(mid, "cont_wrong_token", sios_home=base)
            self.assertFalse(bad2["ok"])
            self.assertEqual(bad2["error"], "invalid_or_expired_token")

            # Preview issues single-use token
            prev = preview_restore(moment_id=mid, sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["needs_confirm"])
            token = prev["confirm_token"]
            self.assertTrue(token.startswith("cont_"))
            self.assertGreaterEqual(len(prev["changes"]), 2)

            # Apply succeeds
            applied = apply_restore(mid, token, sios_home=base)
            self.assertTrue(applied["ok"])
            undo_id = applied["undo_id"]
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "hybrid")
            self.assertTrue(get_focus_status(sios_home=base)["active"])
            pinned_names = {p["name"] for p in list_pinned_apps(sios_home=base)["pinned"]}
            self.assertIn("Firefox", pinned_names)

            # Reusing the same token is rejected
            reused = apply_restore(mid, token, sios_home=base)
            self.assertFalse(reused["ok"])
            self.assertEqual(reused["error"], "invalid_or_expired_token")

            # Undo reverts mode, focus shield, and newly pinned apps
            undone = undo_restore(undo_id=undo_id, sios_home=base)
            self.assertTrue(undone["ok"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "talk")
            self.assertFalse(get_focus_status(sios_home=base)["active"])
            pinned_after = {p["name"] for p in list_pinned_apps(sios_home=base)["pinned"]}
            self.assertNotIn("Firefox", pinned_after)

    def test_rewind_hub_15th_subsystem_integration(self) -> None:
        self.assertIn("session_continuity", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 15)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            set_interface_mode("manual", base_dir=base)
            cap = capture_moment(label="Manual coding", mode="manual", sios_home=base)
            mid = cap["moment"]["id"]

            set_interface_mode("talk", base_dir=base)
            prev = preview_restore(moment_id=mid, sios_home=base)
            applied = apply_restore(mid, prev["confirm_token"], sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "manual")

            tl = list_rewind_timeline(limit=20, base_dir=base)
            cont_entries = [e for e in tl["entries"] if e["source"] == "session_continuity"]
            self.assertEqual(len(cont_entries), 1)
            entry_id = cont_entries[0]["entry_id"]

            req = request_rewind_undo(entry_id=entry_id, base_dir=base)
            self.assertTrue(req["ok"])
            res = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(res["ok"])
            self.assertEqual(get_interface_mode(base_dir=base)["mode"], "talk")

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated requests rejected
                st_unauth_get, _ = _http_json(host, port, "/api/continuity")
                self.assertIn(st_unauth_get, (401, 403))
                st_unauth_post, _ = _http_json(
                    host, port, "/api/continuity/capture", method="POST", body={"label": "Blocked"}
                )
                self.assertIn(st_unauth_post, (401, 403))

                tok = fetch_session_token(host, port)
                st_get, d_get = _http_json(host, port, "/api/continuity", token=tok)
                self.assertEqual(st_get, 200)
                self.assertFalse(d_get["has_moment"])

                st_cap, d_cap = _http_json(
                    host,
                    port,
                    "/api/continuity/capture",
                    method="POST",
                    body={"label": "ProjectAlpha review", "mode": "hybrid"},
                    token=tok,
                )
                self.assertEqual(st_cap, 200)
                self.assertTrue(d_cap["ok"])
                mid = d_cap["moment"]["id"]

                st_prev, d_prev = _http_json(
                    host,
                    port,
                    "/api/continuity/preview-restore",
                    method="POST",
                    body={"moment_id": mid},
                    token=tok,
                )
                self.assertEqual(st_prev, 200)
                ctok = d_prev["confirm_token"]

                st_app, d_app = _http_json(
                    host,
                    port,
                    "/api/continuity/apply-restore",
                    method="POST",
                    body={"moment_id": mid, "confirm_token": ctok},
                    token=tok,
                )
                self.assertEqual(st_app, 200)
                self.assertTrue(d_app["ok"])

                st_undo, d_undo = _http_json(
                    host,
                    port,
                    "/api/continuity/undo",
                    method="POST",
                    body={"undo_id": d_app["undo_id"]},
                    token=tok,
                )
                self.assertEqual(st_undo, 200)
                self.assertTrue(d_undo["ok"])
            finally:
                srv.stop()

    def test_cli_continuity_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            r_cap = subprocess.run(
                [sys.executable, "-m", "sios.cli", "continuity", "capture", "--label", "CLI Moment", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_cap.returncode, 0, r_cap.stderr)
            d_cap = json.loads(r_cap.stdout)
            self.assertTrue(d_cap["ok"])
            self.assertEqual(d_cap["moment"]["label"], "CLI Moment")

            r_stat = subprocess.run(
                [sys.executable, "-m", "sios.cli", "continuity", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_stat.returncode, 0, r_stat.stderr)
            d_stat = json.loads(r_stat.stdout)
            self.assertTrue(d_stat["has_moment"])

            r_res = subprocess.run(
                [sys.executable, "-m", "sios.cli", "resume", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_res.returncode, 0, r_res.stderr)
            d_res = json.loads(r_res.stdout)
            self.assertTrue(d_res["ok"])
            self.assertTrue(d_res["brief"]["has_moment"])
            self.assertTrue(d_res["preview"]["ok"])

    def test_chat_router_and_orchestrator_21st_capability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_save = route_chat_message("save my moment as Writing report", base_dir=base)
            self.assertTrue(r_save.handled)
            self.assertEqual(r_save.intent, "session_continuity_capture")

            for phrase in ("where did I leave off", "resume my session", "pick up where I left off"):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "session_continuity_resume", phrase)
                self.assertFalse(r.data.get("mutated"), phrase)

            caps = list_capabilities()
            cap_ids_all = {c["id"] for c in caps["capabilities"]}
            self.assertIn("session_continuity", cap_ids_all)
            self.assertGreaterEqual(len(cap_ids_all), 21)

            orch = run_orchestrated_request(
                "check my pc health and show where I left off",
                execute_readonly=True,
                sios_home=base,
            )
            self.assertTrue(orch["ok"])
            step_caps = [s["capability"] for s in orch["steps"]]
            self.assertIn("os_checkup", step_caps)
            self.assertIn("session_continuity", step_caps)
            self.assertFalse(any(s.get("mutated") for s in orch["steps"]))

            manifest = verify_protected_core()
            self.assertTrue(manifest["healthy"], manifest)

    def test_headless_chrome_continuity_ui(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            capture_moment(label="Chrome Continuity Test", mode="hybrid", sios_home=base)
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
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged, 0 eager /api/continuity* fetches on initial load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/continuity" in u]
                self.assertEqual(eager, [], f"Eager /api/continuity* fetches detected: {eager}")

                # Open Rewind & Focus tab -> #cc-continuity-card renders cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                card_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-continuity-brief").textContent.includes("Chrome Continuity Test")',
                        'document.getElementById("cc-continuity-card").textContent',
                    )
                )
                self.assertIn("Pick Up Where I Left Off", card_txt)
                self.assertIn("Chrome Continuity Test", card_txt)
                self.assertEqual(cdp.eval_js("window.__pageErrs || []"), [])
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
