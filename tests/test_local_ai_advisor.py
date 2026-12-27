"""Tests for Upgrade 55: Local AI Model Readiness, Hardware-Fit Advisor & Knowledge Continuity (ADR 0129)."""

from __future__ import annotations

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

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.local_ai_advisor import (
    VALID_AI_PROFILES,
    apply_model_profile,
    assess_local_ai_readiness,
    preview_model_profile,
    undo_model_profile,
)
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(predicate_expr: str, value_expr: str = "true", timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({predicate_expr}) {{ resolve({value_expr}); return; }}
        }} catch (e) {{}}
        if (Date.now() - start > {timeout_ms}) {{ reject(new Error({json.dumps("timeout waiting for " + predicate_expr[:40])})); return; }}
        setTimeout(tick, 60);
      }};
      tick();
    }})"""


class TestLocalAiAdvisor(unittest.TestCase):
    def test_hardware_tiers_model_inventory_and_knowledge_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            models_dir = root / "models"
            base.mkdir()
            (models_dir / "manifests" / "registry.ollama.ai" / "library" / "qwen2.5").mkdir(parents=True)
            (models_dir / "manifests" / "registry.ollama.ai" / "library" / "qwen2.5" / "3b").write_text("{}", encoding="utf-8")
            (models_dir / "tiny-local.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)

            # Seed real portable knowledge stores
            (base / "session_continuity.json").write_text(
                json.dumps({"version": 1, "moments": [{"id": "m1"}, {"id": "m2"}]}),
                encoding="utf-8",
            )
            (base / "personal_recipes.json").write_text(
                json.dumps({"version": 1, "custom_recipes": [{"id": "r1"}]}),
                encoding="utf-8",
            )
            (base / "quick_notes.json").write_text(
                json.dumps({"version": 1, "notes": [{"id": "n1"}, {"id": "n2"}, {"id": "n3"}]}),
                encoding="utf-8",
            )
            (base / "smart_home_hub.json").write_text(
                json.dumps({"version": 1, "quick_actions": [{"id": "a1"}]}),
                encoding="utf-8",
            )
            (base / "app_concierge.json").write_text(
                json.dumps({"pinned": ["firefox", "vlc"]}),
                encoding="utf-8",
            )
            (base / "command_palette.json").write_text(
                json.dumps({"version": 1, "recents": [{"id": "c1"}]}),
                encoding="utf-8",
            )

            cases = [
                ({"cpu_cores": 2, "ram_gb": 4.0, "free_disk_gb": 25.0, "has_gpu": False}, "Light PC", "light-fast"),
                ({"cpu_cores": 4, "ram_gb": 12.0, "free_disk_gb": 80.0, "has_gpu": False}, "Everyday PC", "balanced"),
                ({"cpu_cores": 8, "ram_gb": 32.0, "free_disk_gb": 200.0, "has_gpu": False}, "Power PC", "deep-quality"),
                ({"cpu_cores": 16, "ram_gb": 64.0, "free_disk_gb": 500.0, "has_gpu": True}, "Workstation", "deep-quality"),
            ]
            for hw, expected_tier, expected_profile in cases:
                report = assess_local_ai_readiness(
                    sios_home=base,
                    hardware_override=hw,
                    models_dirs=[models_dir],
                )
                self.assertTrue(report["ok"])
                self.assertEqual(report["hardware_tier"], expected_tier)
                self.assertEqual(report["recommended_profile"], expected_profile)
                self.assertEqual(report["active_profile"], "auto")
                self.assertEqual(report["effective_profile"], expected_profile)
                self.assertEqual(report["models"]["count"], 2)
                kc = report["knowledge_continuity"]
                self.assertTrue(kc["intact_across_model_upgrades"])
                self.assertEqual(kc["total_items"], 10)
                self.assertEqual(kc["stores_present"], 6)
                self.assertIn("100%", kc["guarantee"])

    def test_profile_preview_apply_token_guards_undo_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            bad = preview_model_profile("turbo-ultra", sios_home=base)
            self.assertFalse(bad["ok"])

            prev = preview_model_profile("balanced", sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertFalse(prev["mutated"])
            tok = prev["confirm_token"]
            self.assertTrue(tok.startswith("ai_"))

            # Reject missing or wrong token or mismatched profile
            self.assertFalse(apply_model_profile("balanced", None, sios_home=base)["ok"])
            self.assertFalse(apply_model_profile("balanced", "ai_wrong", sios_home=base)["ok"])
            self.assertFalse(apply_model_profile("deep-quality", tok, sios_home=base)["ok"])

            # Apply succeeds once
            applied = apply_model_profile("balanced", tok, sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["active_profile"], "balanced")
            self.assertEqual(applied["previous_profile"], "auto")

            # Reused token rejected
            reused = apply_model_profile("balanced", tok, sios_home=base)
            self.assertFalse(reused["ok"])

            # 0o600 permissions on store file
            store_file = base / "local_ai_advisor.json"
            self.assertTrue(store_file.is_file())
            self.assertEqual(stat.S_IMODE(store_file.stat().st_mode), 0o600)

            # Undo restores previous profile
            undone = undo_model_profile(undo_id=applied["undo_id"], sios_home=base)
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["restored_profile"], "auto")

            after = assess_local_ai_readiness(sios_home=base, models_dirs=[])
            self.assertEqual(after["active_profile"], "auto")
            self.assertEqual(tuple(after["valid_profiles"]), VALID_AI_PROFILES)

    def test_rewind_hub_17_subsystems_integration(self) -> None:
        self.assertIn("local_ai_advisor", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 17)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            prev = preview_model_profile("light-fast", sios_home=base)
            applied = apply_model_profile("light-fast", prev["confirm_token"], sios_home=base)
            self.assertTrue(applied["ok"])

            tl = list_rewind_timeline(limit=25, base_dir=base)
            ai_items = [it for it in tl["entries"] if it["source"] == "local_ai_advisor"]
            self.assertEqual(len(ai_items), 1)

            req = request_rewind_undo(source="local_ai_advisor", base_dir=base)
            self.assertTrue(req["ok"])
            done = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(done["ok"])

            after = assess_local_ai_readiness(sios_home=base, models_dirs=[])
            self.assertEqual(after["active_profile"], "auto")

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            base_url = f"http://{host}:{port}"
            token = srv.session_token
            try:
                # Unauthenticated rejected
                code, _ = _http_json(f"{base_url}/api/ai/readiness")
                self.assertEqual(code, 403)
                code, _ = _http_json(
                    f"{base_url}/api/ai/profile/preview",
                    method="POST",
                    body={"profile": "balanced"},
                )
                self.assertEqual(code, 403)

                # Authenticated flow
                code, ready = _http_json(f"{base_url}/api/ai/readiness", token=token)
                self.assertEqual(code, 200)
                self.assertTrue(ready["ok"])
                self.assertIn(ready["hardware_tier"], ("Light PC", "Everyday PC", "Power PC", "Workstation"))

                code, prev = _http_json(
                    f"{base_url}/api/ai/profile/preview",
                    method="POST",
                    token=token,
                    body={"profile": "balanced"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(prev["ok"])

                code, app = _http_json(
                    f"{base_url}/api/ai/profile/apply",
                    method="POST",
                    token=token,
                    body={"profile": "balanced", "confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(app["active_profile"], "balanced")

                code, und = _http_json(
                    f"{base_url}/api/ai/profile/undo",
                    method="POST",
                    token=token,
                    body={"undo_id": app["undo_id"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(und["restored_profile"], "auto")
            finally:
                srv.stop()

    def test_cli_ai_ready_and_ai_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "ai-ready", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertIn("knowledge_continuity", d1)

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "ai-profile", "balanced", "--preview", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["profile"], "balanced")
            self.assertFalse(d2["mutated"])
            self.assertTrue(d2["confirm_token"].startswith("ai_"))

    def test_chat_router_orchestrator_and_command_palette(self) -> None:
        caps = list_capabilities()
        cap_ids = [c["id"] for c in caps["capabilities"]]
        self.assertIn("local_ai_advisor", cap_ids)
        self.assertGreaterEqual(len(cap_ids), 26)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            r1 = route_chat_message("how is my local ai", base_dir=base)
            self.assertIsNotNone(r1)
            self.assertEqual(r1.intent, "local_ai_readiness")

            r2 = route_chat_message("which model fits my pc", base_dir=base)
            self.assertIsNotNone(r2)
            self.assertEqual(r2.intent, "local_ai_readiness")

            r3 = route_chat_message("switch ai profile balanced", base_dir=base)
            self.assertIsNotNone(r3)
            self.assertEqual(r3.intent, "local_ai_profile_preview")
            self.assertFalse(r3.data["mutated"])

            orch = run_orchestrated_request("check ai readiness", sios_home=base)
            self.assertTrue(orch["ok"])
            self.assertEqual(orch["steps"][0]["capability"], "local_ai_advisor")

            for q in ("local ai", "model readiness", "ai profile", "knowledge continuity"):
                pal = search_palette(query=q, limit=10, sios_home=base)
                ids = [it["id"] for it in pal["items"]]
                self.assertTrue(any("local_ai_advisor" in i for i in ids), (q, ids))

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_local_ai_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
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
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-local-ai-card"))'
                    )
                )

                # 12 tabs unchanged, 0 eager /api/ai/* fetches on initial load
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      eagerAi: (window.__ccFetchLog || []).filter(u => u.includes("/api/ai")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["eagerAi"], [])

                # Open Control Center on Models & Voice tab -> lazy loads /api/ai/readiness and renders 4 rows
                cdp.eval_js('window.__siosControlCenter.openTab("models")')
                titles = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-local-ai-details .cc-row").length === 4',
                        'Array.from(document.querySelectorAll("#cc-local-ai-details strong")).map(el => el.textContent)',
                    )
                )
                self.assertEqual(len(titles), 4)
                self.assertTrue(any("Hardware Fit" in t for t in titles))
                self.assertIn("Knowledge Continuity Across Upgrades", titles)

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
