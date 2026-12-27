"""Comprehensive tests for Modular web_shell.py Router & Unified Command Palette (ADR 0126)."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from sios.core.app_concierge import pin_app
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import (
    list_recent_picks,
    record_palette_pick,
    search_palette,
)
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.quick_notes import add_note, toggle_note_pin
from sios.core.session_continuity import capture_moment
from sios.core.smart_home_hub import add_quick_action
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


class TestCommandPaletteAndRouter(unittest.TestCase):
    def test_web_shell_do_get_and_do_post_line_counts_and_compat(self) -> None:
        ws_path = Path(__file__).resolve().parents[1] / "src" / "sios" / "ui" / "web_shell.py"
        tree = ast.parse(ws_path.read_text(encoding="utf-8"), feature_version=(3, 10))
        lengths: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "_BreathRequestHandler":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name in ("do_GET", "do_POST"):
                        lengths[item.name] = (item.end_lineno or item.lineno) - item.lineno + 1
        self.assertIn("do_GET", lengths)
        self.assertIn("do_POST", lengths)
        self.assertLessEqual(lengths["do_GET"], 90, f"do_GET too long: {lengths['do_GET']}")
        self.assertLessEqual(lengths["do_POST"], 90, f"do_POST too long: {lengths['do_POST']}")

    def test_search_palette_sources_recents_boost_scrubbing_and_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            pin_app("Blender", category="app", sios_home=base)
            capture_moment(label="ProjectAlpha Review", mode="hybrid", sios_home=base)
            add_quick_action("Morning Check", "run pc health checkup", sios_home=base)
            note = add_note("Prepare ProjectAlpha deck", sios_home=base)
            toggle_note_pin(note["note"]["id"], sios_home=base)

            # Empty query returns personalized/top actions
            empty = search_palette("", limit=12, sios_home=base)
            self.assertTrue(empty["ok"])
            self.assertGreater(empty["total_indexed"], 35)
            self.assertEqual(empty["count"], 12)

            # Search across every indexed source
            for q, expected_kind in (
                ("pdf", "capability"),
                ("blender", "app"),
                ("ProjectAlpha Review", "moment"),
                ("Morning Check", "quick_action"),
                ("ProjectAlpha deck", "note"),
                ("hybrid mode", "mode"),
                ("privacy", "capability"),
            ):
                res = search_palette(q, limit=12, sios_home=base)
                self.assertTrue(res["ok"], q)
                kinds = [it["kind"] for it in res["items"]]
                self.assertIn(expected_kind, kinds, f"Expected kind {expected_kind} for query {q!r}, got {res['items']}")

            # Record pick with secret-like text -> scrubbed + 0o600 permissions + recent boost
            pick = record_palette_pick(
                "cap:archive_extract",
                title="Unzip token=ghp_1234567890abcdef1234567890",
                prompt="extract secret=sk-abcdef1234567890",
                sios_home=base,
            )
            self.assertTrue(pick["ok"])
            self.assertNotIn("ghp_1234567890", pick["item"]["title"])
            self.assertNotIn("sk-abcdef1234567890", pick["item"]["prompt"])
            store_path = base / "command_palette.json"
            self.assertTrue(store_path.is_file())
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)

            # Pick again to boost frequency and verify top ranking on empty query
            record_palette_pick("cap:archive_extract", title="Unzip or Compress Archives", sios_home=base)
            recents = list_recent_picks(limit=8, sios_home=base)
            self.assertTrue(recents["ok"])
            self.assertEqual(recents["recents"][0]["item_id"], "cap:archive_extract")
            self.assertEqual(recents["recents"][0]["count"], 2)

            boosted = search_palette("", limit=5, sios_home=base)
            self.assertEqual(boosted["items"][0]["id"], "cap:archive_extract")
            self.assertGreater(boosted["items"][0]["recent_boost"], 0.0)

    def test_authenticated_api_and_existing_route_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated requests must be rejected
                st, _ = _http_json(host, port, "GET", "/api/palette/search?q=pdf")
                self.assertEqual(st, 403)
                st, _ = _http_json(host, port, "POST", "/api/palette/pick", body={"item_id": "cap:pdf_merge"})
                self.assertEqual(st, 403)

                # Authenticated palette search
                st, data = _http_json(host, port, "GET", "/api/palette/search?q=pdf&limit=5", token=srv.session_token)
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertGreaterEqual(data["count"], 1)
                self.assertIn("cap:pdf_merge", [it["id"] for it in data["items"]])

                # Authenticated palette pick
                st, pick = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/palette/pick",
                    token=srv.session_token,
                    body={"item_id": "cap:pdf_merge", "title": "Merge or Split PDFs", "prompt": "merge my pdfs"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(pick["ok"])

                # Regression checks for refactored GET and POST routes
                st, ov = _http_json(host, port, "GET", "/api/overview", token=srv.session_token)
                self.assertEqual(st, 200)
                self.assertIsInstance(ov, dict)
                st, th = _http_json(host, port, "GET", "/api/home/today", token=srv.session_token)
                self.assertEqual(st, 200)
                self.assertTrue(th["ok"])
                st, chat = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/chat",
                    token=srv.session_token,
                    body={"text": "find action pdf", "lang": "en"},
                )
                self.assertEqual(st, 200)
                self.assertIn("pdf", str(chat.get("reply", "")).lower())
            finally:
                srv.stop()

    def test_cli_chat_router_and_orchestrator_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # CLI: sios find-action "pdf" --json
            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            proc = subprocess.run(
                [sys.executable, "-m", "sios.cli", "find-action", "pdf", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertIn("cap:pdf_merge", [it["id"] for it in payload["items"]])

            # Chat router read-only routes
            for phrase in ("find action pdf", "search commands battery", "open command palette"):
                res = route_chat_message(phrase, base_dir=base)
                self.assertEqual(res.intent, "command_palette_search", phrase)
                self.assertTrue(res.data.get("read_only"), phrase)
                self.assertFalse(res.data.get("mutated"), phrase)

            # Orchestrator 23rd capability
            caps = list_capabilities()
            cap_ids = {c["id"] for c in caps["capabilities"]}
            self.assertIn("command_palette", cap_ids)
            self.assertGreaterEqual(len(cap_ids), 23)

            orch = run_orchestrated_request("find action pdf and run pc health checkup", sios_home=base)
            self.assertTrue(orch["ok"])
            step_caps = [s["capability"] for s in orch["steps"]]
            self.assertIn("command_palette", step_caps)
            self.assertIn("os_checkup", step_caps)

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_command_palette_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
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
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-palette-overlay"))'
                    )
                )

                # 12 tabs unchanged, palette hidden by default, 0 eager /api/palette/* fetches
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      paletteHidden: Boolean(document.getElementById("cc-palette-overlay")?.hidden),
                      eagerPalette: (window.__ccFetchLog || []).filter(u => u.includes("/api/palette")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertTrue(init_state["paletteHidden"])
                self.assertEqual(init_state["eagerPalette"], [])

                # Ctrl+K opens #cc-palette-overlay and renders results
                cdp.eval_js(
                    'document.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }))'
                )
                cdp.eval_js(
                    _wait_js(
                        '!document.getElementById("cc-palette-overlay").hidden && document.querySelectorAll("#cc-palette-results .cc-palette-item").length > 0'
                    )
                )

                # Type "pdf" and verify PDF capability renders via safe DOM nodes
                cdp.eval_js(
                    """(() => {
                      const inp = document.getElementById("cc-palette-input");
                      inp.value = "pdf";
                      inp.dispatchEvent(new Event("input", { bubbles: true }));
                    })()"""
                )
                pdf_titles = cdp.eval_js(
                    _wait_js(
                        'Array.from(document.querySelectorAll("#cc-palette-results .cc-palette-item-title")).some(el => (el.textContent || "").toLowerCase().includes("pdf"))',
                        'Array.from(document.querySelectorAll("#cc-palette-results .cc-palette-item-title")).map(el => el.textContent)',
                    )
                )
                self.assertTrue(any("pdf" in t.lower() for t in pdf_titles), pdf_titles)

                # Escape closes #cc-palette-overlay cleanly
                cdp.eval_js('document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }))')
                closed = cdp.eval_js('Boolean(document.getElementById("cc-palette-overlay").hidden)')
                self.assertTrue(closed, "Escape did not close #cc-palette-overlay")

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
