"""Tests for Personal Plain-English Recipes & One-Click Workflows (ADR 0127)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from typing import Iterator
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.personal_recipes import (
    MAX_CUSTOM_RECIPES,
    delete_recipe,
    list_recipes,
    preview_recipe,
    run_recipe,
    save_recipe,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


@contextmanager
def _retrying_tempdir() -> Iterator[str]:
    """Remove a Chrome test directory, retrying if browser children finish writing late."""
    td = tempfile.mkdtemp()
    try:
        yield td
    finally:
        for attempt in range(20):
            try:
                shutil.rmtree(td)
                break
            except OSError:
                if not os.path.exists(td):
                    break
                if attempt == 19:
                    raise
            time.sleep(0.1)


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
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return err.code, payload


def _wait_js(cond_js: str, val_js: str = "true", timeout_ms: int = 12000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({cond_js}) {{ resolve({val_js}); return; }}
        }} catch (e) {{}}
        if (Date.now() - start > {timeout_ms}) {{ reject(new Error("timeout waiting for condition")); return; }}
        setTimeout(tick, 40);
      }};
      tick();
    }})"""


class TestPersonalRecipes(unittest.TestCase):
    def test_builtin_custom_crud_perms_scrubbing_and_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            initial = list_recipes(sios_home=base)
            self.assertTrue(initial["ok"])
            self.assertEqual(initial["builtin_count"], 4)
            self.assertEqual(initial["custom_count"], 0)
            builtin_ids = [r["id"] for r in initial["recipes"]]
            self.assertEqual(
                builtin_ids,
                ["morning-brief", "deep-work", "safe-cleanup-check", "game-readiness"],
            )

            # Built-in cannot be deleted or overwritten
            del_bi = delete_recipe("morning-brief", sios_home=base)
            self.assertFalse(del_bi["ok"])
            self.assertEqual(del_bi["error"], "cannot_delete_builtin")

            ov_bi = save_recipe("Morning Brief", "check my pc health", sios_home=base)
            self.assertFalse(ov_bi["ok"])
            self.assertEqual(ov_bi["error"], "builtin_reserved")

            # Save custom recipe with secret-like strings -> scrubbed + 0o600 store
            saved = save_recipe(
                "Alex Check ghp_secret1234567890",
                "check my pc health and check battery token=supersecret12345",
                description="My bearer abcdefghijklmnop check",
                sios_home=base,
            )
            self.assertTrue(saved["ok"])
            rec = saved["recipe"]
            self.assertNotIn("ghp_secret1234567890", rec["name"])
            self.assertNotIn("supersecret12345", rec["prompt"])
            self.assertNotIn("abcdefghijklmnop", rec["description"])
            self.assertGreaterEqual(saved["plan_preview"]["step_count"], 2)
            self.assertFalse(saved["plan_preview"]["mutating"])

            store_path = base / "personal_recipes.json"
            self.assertTrue(store_path.is_file())
            mode = stat.S_IMODE(store_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            raw = store_path.read_text(encoding="utf-8")
            self.assertNotIn("ghp_secret1234567890", raw)
            self.assertNotIn("supersecret12345", raw)

            # Delete custom recipe succeeds
            deleted = delete_recipe(rec["id"], sios_home=base)
            self.assertTrue(deleted["ok"])
            self.assertEqual(deleted["custom_count"], 0)

            # 30 custom recipe cap
            for idx in range(MAX_CUSTOM_RECIPES):
                r = save_recipe(f"ProjectAlpha Routine {idx}", "check my pc health", sios_home=base)
                self.assertTrue(r["ok"], f"Failed saving recipe {idx}: {r}")
            over = save_recipe("One Too Many", "check my pc health", sios_home=base)
            self.assertFalse(over["ok"])
            self.assertEqual(over["error"], "max_recipes_reached")

    def test_readonly_run_and_mutating_confirm_token_gating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = Path(td) / "home"
            home.mkdir()

            # Read-only built-in recipe runs immediately and increments run_count
            res = run_recipe("Morning Brief", sios_home=base, home_dir=home)
            self.assertTrue(res["ok"])
            self.assertTrue(res["executed"])
            self.assertFalse(res["mutating"])
            self.assertFalse(res["requires_confirmation"])
            self.assertEqual(res["step_count"], 3)
            self.assertEqual(res["executed_count"], 3)
            self.assertEqual(res["recipe"]["run_count"], 1)
            self.assertIsNotNone(res["recipe"]["last_run_at"])

            # Custom mutating recipe requires preview + single-use confirm_token
            saved = save_recipe(
                "Cleanup Routine",
                "check my pc health, then clean up my storage",
                sios_home=base,
            )
            self.assertTrue(saved["ok"])
            self.assertTrue(saved["plan_preview"]["mutating"])

            # Direct preview_recipe also returns a single-use confirm_token
            prev = preview_recipe("Cleanup Routine", sios_home=base, home_dir=home)
            self.assertTrue(prev["ok"] and prev["preview"] and prev["requires_confirmation"])
            self.assertTrue(isinstance(prev.get("confirm_token"), str))

            # Running without token returns preview + confirm_token and does NOT execute
            gated = run_recipe("Cleanup Routine", sios_home=base, home_dir=home)
            self.assertTrue(gated["ok"])
            self.assertFalse(gated["executed"])
            self.assertTrue(gated["mutating"])
            self.assertTrue(gated["requires_confirmation"])
            token = gated.get("confirm_token")
            self.assertTrue(isinstance(token, str) and len(token) >= 16)

            # Wrong token rejected
            bad = run_recipe("Cleanup Routine", confirm_token="wrong-token", sios_home=base, home_dir=home)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "invalid_or_expired_confirm_token")

            # Valid single-use token succeeds
            confirmed = run_recipe("Cleanup Routine", confirm_token=token, sios_home=base, home_dir=home)
            self.assertTrue(confirmed["ok"])
            self.assertTrue(confirmed["executed"])
            self.assertTrue(confirmed["confirmed"])
            self.assertEqual(confirmed["recipe"]["run_count"], 1)

            # Reusing the same token fails (single-use)
            reused = run_recipe("Cleanup Routine", confirm_token=token, sios_home=base, home_dir=home)
            self.assertFalse(reused["ok"])
            self.assertEqual(reused["error"], "invalid_or_expired_confirm_token")

    def test_command_palette_indexes_builtin_and_custom_recipes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            save_recipe("ProjectAlpha Wrapup", "check my pc health and check startup speed", sios_home=base)

            res_bi = search_palette("Morning Brief", limit=10, sios_home=base)
            self.assertTrue(res_bi["ok"])
            items_bi = res_bi["items"]
            self.assertTrue(
                any(it["kind"] == "recipe" and it["id"] == "recipe:morning-brief" for it in items_bi),
                items_bi,
            )

            res_cu = search_palette("ProjectAlpha Wrapup", limit=10, sios_home=base)
            self.assertTrue(
                any(it["kind"] == "recipe" and it["id"] == "recipe:projectalpha-wrapup" for it in res_cu["items"]),
                res_cu["items"],
            )

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                tok = srv.session_token
                url_base = f"http://{host}:{port}"

                # Unauthenticated rejected
                st, _ = _http_json(f"{url_base}/api/recipes")
                self.assertEqual(st, 403)
                st, _ = _http_json(
                    f"{url_base}/api/recipes/save",
                    method="POST",
                    body={"name": "Nope", "prompt": "check my pc health"},
                )
                self.assertEqual(st, 403)

                # Authenticated GET /api/recipes
                st, listed = _http_json(f"{url_base}/api/recipes", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(listed["builtin_count"], 4)

                # Authenticated POST /api/recipes/save
                st, saved = _http_json(
                    f"{url_base}/api/recipes/save",
                    method="POST",
                    token=tok,
                    body={"name": "Evening Check", "prompt": "check my pc health and check startup speed"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(saved["ok"])
                rid = saved["recipe"]["id"]

                # Authenticated POST /api/recipes/run
                st, ran = _http_json(
                    f"{url_base}/api/recipes/run",
                    method="POST",
                    token=tok,
                    body={"id": rid},
                )
                self.assertEqual(st, 200)
                self.assertTrue(ran["executed"])
                self.assertEqual(ran["recipe"]["run_count"], 1)

                # Authenticated POST /api/recipes/delete
                st, deleted = _http_json(
                    f"{url_base}/api/recipes/delete",
                    method="POST",
                    token=tok,
                    body={"id": rid},
                )
                self.assertEqual(st, 200)
                self.assertTrue(deleted["ok"])
            finally:
                srv.stop()

    def test_cli_recipes_and_run_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "recipes", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["builtin_count"], 4)

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "run-recipe", "Morning Brief", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertTrue(d2["executed"])
            self.assertEqual(d2["recipe"]["id"], "morning-brief")

    def test_chat_router_and_orchestrator_24th_capability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_list = route_chat_message("show personal recipes", base_dir=base)
            self.assertIsNotNone(r_list)
            self.assertEqual(r_list.intent, "personal_recipes_list")
            self.assertTrue(r_list.data.get("read_only"))
            self.assertFalse(r_list.data.get("mutated"))

            r_run = route_chat_message("run recipe Morning Brief", base_dir=base)
            self.assertIsNotNone(r_run)
            self.assertEqual(r_run.intent, "personal_recipe_run")
            self.assertTrue(r_run.data.get("read_only"))
            self.assertFalse(r_run.data.get("mutated"))

            # Orchestrator 24th capability
            caps = list_capabilities()
            cap_ids = {c["id"] for c in caps["capabilities"]}
            self.assertIn("personal_recipes", cap_ids)
            self.assertGreaterEqual(len(cap_ids), 24)

            orch = run_orchestrated_request("show personal recipes and check startup speed", sios_home=base)
            self.assertTrue(orch["ok"])
            step_caps = [s["capability"] for s in orch["steps"]]
            self.assertIn("personal_recipes", step_caps)
            self.assertIn("power_startup", step_caps)

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_personal_recipes_ui(self) -> None:
        # Implemented below; cleanup retries handle Chrome children finishing late.
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with _retrying_tempdir() as td:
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
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-personal-recipes-card"))'
                    )
                )

                # 12 tabs unchanged, 0 eager /api/recipes* fetches on initial load
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      eagerRecipes: (window.__ccFetchLog || []).filter(u => u.includes("/api/recipes")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["eagerRecipes"], [])

                # Open Control Center on the Memory & Habits tab -> lazy loads /api/recipes
                cdp.eval_js('window.__siosControlCenter.openTab("memory")')
                titles = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-personal-recipes-list .cc-row").length >= 4',
                        'Array.from(document.querySelectorAll("#cc-personal-recipes-list strong")).map(el => el.textContent)',
                    )
                )
                self.assertTrue(any("Morning Brief" in t for t in titles), titles)
                self.assertTrue(any("Game Readiness" in t for t in titles), titles)

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
