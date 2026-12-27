"""Comprehensive tests for Smart Home Today Hub & Hybrid Assist (ADR 0125)."""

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
from typing import Any

from sios.core.app_concierge import pin_app
from sios.core.chat_router import route_chat_message
from sios.core.focus_shield import start_focus_session
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.quick_notes import add_note, toggle_note_pin
from sios.core.session_continuity import capture_moment
from sios.core.smart_home_hub import (
    add_quick_action,
    build_today_hub,
    dismiss_card,
    remove_quick_action,
    reset_dismissed_cards,
    suggest_hybrid_assist,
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
    headers: dict[str, str] = {}
    if token:
        headers["X-SiOS-Token"] = token
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(cond_js: str, return_js: str = "true", timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        "const t0 = Date.now();"
        "const tick = () => {"
        f"  try {{ if ({cond_js}) {{ resolve({return_js}); return; }} }} catch (e) {{}}"
        f"  if (Date.now() - t0 > {timeout_ms}) {{ reject(new Error('timeout waiting for condition')); return; }}"
        "  setTimeout(tick, 50);"
        "}; tick();"
        "})"
    )


class TestSmartHomeHub(unittest.TestCase):
    def test_today_hub_synthesis_custom_actions_dismissals_and_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # Empty state still produces 3-6 clean starter cards
            empty_hub = build_today_hub(sios_home=base)
            self.assertTrue(empty_hub["ok"])
            self.assertEqual(empty_hub["greeting"], "What do you want to do today?")
            self.assertGreaterEqual(len(empty_hub["cards"]), 3)
            self.assertLessEqual(len(empty_hub["cards"]), 6)
            self.assertTrue(all(c["mutating"] is False for c in empty_hub["cards"]))

            # Populate real local signals
            capture_moment(label="ProjectAlpha Draft", mode="hybrid", sios_home=base)
            start_focus_session(minutes=25, label="Deep Writing", sios_home=base)
            note = add_note("Review ProjectAlpha milestones", sios_home=base)
            toggle_note_pin(note["note"]["id"], sios_home=base)
            pin_app("LibreOffice", category="app", sios_home=base)

            # Add custom quick action with secret-like text -> scrubbed + 0o600 store
            qa = add_quick_action(
                "Morning Brief",
                "check my pc health with token=ghp_1234567890abcdef1234567890",
                sios_home=base,
            )
            self.assertTrue(qa["ok"])
            self.assertNotIn("ghp_1234567890", qa["action"]["prompt"])
            store_path = base / "smart_home_hub.json"
            self.assertTrue(store_path.is_file())
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)

            hub = build_today_hub(sios_home=base)
            self.assertTrue(hub["ok"])
            self.assertTrue(hub["signals"]["has_moment"])
            self.assertTrue(hub["signals"]["focus_active"])
            self.assertEqual(hub["signals"]["notes_pinned"], 1)
            self.assertEqual(hub["signals"]["pinned_apps_count"], 1)
            self.assertIn("ProjectAlpha Draft", hub["plain_brief"])
            card_ids = [c["id"] for c in hub["cards"]]
            self.assertIn(qa["action"]["id"], card_ids)
            self.assertIn("resume_moment", card_ids)
            self.assertIn("focus_active", card_ids)
            self.assertIn("pinned_notes", card_ids)

            # Dismiss a card and verify it is excluded, then reset
            dis = dismiss_card("resume_moment", sios_home=base)
            self.assertTrue(dis["ok"])
            hub2 = build_today_hub(sios_home=base)
            self.assertNotIn("resume_moment", [c["id"] for c in hub2["cards"]])

            rst = reset_dismissed_cards(sios_home=base)
            self.assertTrue(rst["ok"])
            hub3 = build_today_hub(sios_home=base)
            self.assertIn("resume_moment", [c["id"] for c in hub3["cards"]])

            # Remove custom quick action
            rm = remove_quick_action(qa["action"]["id"], sios_home=base)
            self.assertTrue(rm["ok"])
            hub4 = build_today_hub(sios_home=base)
            self.assertNotIn(qa["action"]["id"], [c["id"] for c in hub4["cards"]])

    def test_suggest_hybrid_assist_intents_and_fallback(self) -> None:
        cases = [
            ("I want to merge two PDFs together", "pdf_merge"),
            ("I can't open this docx document", "doc_reader"),
            ("my disk is full and I need to free space", "duplicate_scan"),
            ("my laptop is slow and the fan is loud", "power_startup"),
            ("how do I run a Windows .exe PC game", "app_concierge"),
            ("I made a mistake and want to undo", "rewind_hub"),
            ("where did I leave off yesterday", "session_continuity"),
            ("how do I unzip this archive.zip file", "archive_extract"),
            ("batch rename and convert png to jpg", "file_convert"),
            ("mute notifications for deep work focus", "focus_status"),
            ("show my reminders and notes", "quick_notes"),
        ]
        for hint, expected_cap in cases:
            res = suggest_hybrid_assist(hint, mode="hybrid")
            self.assertTrue(res["ok"], hint)
            self.assertTrue(res["matched"], hint)
            self.assertTrue(res["preview_only"], hint)
            self.assertFalse(res["mutating"], hint)
            self.assertEqual(res["capability"], expected_cap, hint)
            self.assertIn("is this what you wanted to do?", res["question"].lower(), hint)
            self.assertGreaterEqual(len(res["steps"]), 2, hint)

        # Unknown hint -> graceful jargon-free fallback
        fb = suggest_hybrid_assist("something completely mysterious xyzzy", mode="manual")
        self.assertTrue(fb["ok"])
        self.assertFalse(fb["matched"])
        self.assertEqual(fb["mode"], "manual")
        self.assertTrue(fb["preview_only"])
        self.assertFalse(fb["mutating"])
        self.assertIn("is this what you wanted to do?", fb["question"].lower())

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated requests rejected
                for method, path, body in (
                    ("GET", "/api/home/today", None),
                    ("POST", "/api/home/assist", {"hint": "my disk is full"}),
                    ("POST", "/api/home/quick-action", {"action": "add", "title": "T", "prompt": "P"}),
                    ("POST", "/api/home/dismiss", {"action": "dismiss", "card_id": "os_checkup"}),
                ):
                    st, _ = _http_json(host, port, method, path, body=body)
                    self.assertIn(st, (401, 403), f"{method} {path}")

                tok = srv.session_token
                st, hub = _http_json(host, port, "GET", "/api/home/today", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(hub["greeting"], "What do you want to do today?")

                st, assist = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/home/assist",
                    token=tok,
                    body={"hint": "my disk is full", "mode": "hybrid"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(assist["preview_only"])
                self.assertEqual(assist["capability"], "duplicate_scan")

                st, qa = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/home/quick-action",
                    token=tok,
                    body={"action": "add", "title": "Alex Shortcut", "prompt": "check my pc health"},
                )
                self.assertEqual(st, 200)
                qa_id = qa["action"]["id"]

                st, dis = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/home/dismiss",
                    token=tok,
                    body={"action": "dismiss", "card_id": "os_checkup"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(dis["ok"])

                st, rst = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/home/dismiss",
                    token=tok,
                    body={"action": "reset"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(rst["ok"])

                st, rm = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/home/quick-action",
                    token=tok,
                    body={"action": "remove", "id": qa_id},
                )
                self.assertEqual(st, 200)
                self.assertTrue(rm["ok"])
            finally:
                srv.stop()

    def test_cli_chat_router_orchestrator_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            p_today = subprocess.run(
                [sys.executable, "-m", "sios.cli", "today", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p_today.returncode, 0, p_today.stderr)
            today_json = json.loads(p_today.stdout)
            self.assertTrue(today_json["ok"])
            self.assertEqual(today_json["greeting"], "What do you want to do today?")

            p_assist = subprocess.run(
                [sys.executable, "-m", "sios.cli", "assist", "my disk is full", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p_assist.returncode, 0, p_assist.stderr)
            assist_json = json.loads(p_assist.stdout)
            self.assertTrue(assist_json["ok"])
            self.assertTrue(assist_json["preview_only"])
            self.assertEqual(assist_json["capability"], "duplicate_scan")

            # Chat router read-only/preview routes
            for phrase in ("what should I do today", "show my today hub"):
                r = route_chat_message(phrase, base_dir=base)
                self.assertTrue(r.handled, phrase)
                self.assertEqual(r.intent, "smart_home_today_hub", phrase)
                self.assertFalse(r.data.get("mutated"), phrase)

            r_assist = route_chat_message("hybrid assist merge my PDFs", base_dir=base)
            self.assertTrue(r_assist.handled)
            self.assertEqual(r_assist.intent, "smart_home_hybrid_assist")
            self.assertTrue(r_assist.data.get("preview_only"))
            self.assertFalse(r_assist.data.get("mutated"))

            # Orchestrator 22nd capability + compound chaining
            caps = list_capabilities()
            cap_ids = {c["id"] for c in caps["capabilities"]}
            self.assertIn("smart_home_hub", cap_ids)
            self.assertGreaterEqual(len(cap_ids), 22)

            orch = run_orchestrated_request(
                "show my today hub and check my pc health",
                execute_readonly=True,
                sios_home=base,
            )
            self.assertTrue(orch["ok"])
            step_caps = [s["capability"] for s in orch["steps"]]
            self.assertIn("smart_home_hub", step_caps)
            self.assertIn("os_checkup", step_caps)
            self.assertFalse(any(s.get("mutated") for s in orch["steps"]))

            manifest = verify_protected_core()
            self.assertTrue(manifest["healthy"], manifest)

    def test_headless_chrome_today_hub_ui(self) -> None:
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

            capture_moment(label="Chrome Today Hub Moment", mode="hybrid", sios_home=base)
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

                # 12 tabs unchanged, 0 eager /api/home/* fetches on initial load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/home/" in u]
                self.assertEqual(eager, [], f"Eager /api/home/* fetches detected: {eager}")

                # Open Health & Activity tab -> #cc-today-hub-card renders cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("health")')
                card_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-today-hub-brief").textContent.includes("Chrome Today Hub Moment")',
                        'document.getElementById("cc-today-hub-card").textContent',
                    )
                )
                self.assertIn("Today Hub & Hybrid Assist", card_txt)
                self.assertIn("What do you want to do today?", card_txt)
                self.assertIn("Chrome Today Hub Moment", card_txt)

                # Submit Hybrid Assist hint inside the card -> renders preview suggestion
                cdp.eval_js(
                    '(() => { const inp = document.getElementById("cc-today-assist-input"); inp.value = "my disk is full"; document.getElementById("cc-today-assist-form").requestSubmit(); })()'
                )
                assist_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-today-assist-result").textContent.toLowerCase().includes("is this what you wanted to do?")',
                        'document.getElementById("cc-today-assist-result").textContent',
                    )
                )
                self.assertIn("is this what you wanted to do?", assist_txt.lower())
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
